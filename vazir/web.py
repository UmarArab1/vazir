"""Локальный Web UI backend для vazir на базе stdlib ThreadingHTTPServer + SSE."""

from __future__ import annotations

import json
import mimetypes
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError, TaskCancelled
from vazir.cli_commands import apply_setting, session_to_markdown
from vazir.context.mapper import GitDetector, collect_files, estimate_tokens
from vazir.context.notes import add_note, load_notes, notes_path
from vazir.core.config import (
    ACCESS_LEVELS,
    MAX_NOTES_BYTES,
    MODEL_SELECTION_MODES,
    PROMPT_MODES,
    THINKING_LEVELS,
    VazirConfig,
    discover_ollama_models,
    merge_ollama_models,
    save_cli_config,
    save_models_config,
    save_prompts_config,
)
from vazir.core.doctor import run_doctor
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside
from vazir.core.sessions import (
    SessionManager,
    SessionRecord,
    extract_user_prompt_text,
    session_to_state,
    state_to_session,
)
from vazir.tools.fs import read_file, write_text
from vazir.tools.lsp import LSPManager

_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_COOKIE_NAME = "vazir_token"
_MAX_BODY_BYTES = 15 * 1024 * 1024  # поддержка вложенных скриншотов в base64
_HTML_INCLUDE_RE = re.compile(r"<!--\s*include:([a-zA-Z0-9_./-]+)\s*-->")


def _render_html_with_includes(static_root: Path, target: Path, depth: int = 0) -> bytes:
    """Безопасно подставляет HTML-фрагменты из static_root при отдаче .html страниц."""
    text = target.read_text(encoding="utf-8")
    if depth >= 4:
        return text.encode("utf-8")

    def _replace(match: re.Match[str]) -> str:
        rel = match.group(1).lstrip("/")
        inc = (static_root / rel).resolve()
        try:
            inc.relative_to(static_root)
        except ValueError:
            return ""
        if not inc.is_file():
            return ""
        return _render_html_with_includes(static_root, inc, depth + 1).decode("utf-8")

    return _HTML_INCLUDE_RE.sub(_replace, text).encode("utf-8")


def get_web_static_dir() -> Path:
    """Возвращает каталог vazir/web_static с учётом сборки PyInstaller (_MEIPASS)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "vazir" / "web_static"
        if bundled.is_dir():
            return bundled
    return Path(__file__).resolve().parent / "web_static"


def _extract_hostname(header_val: str) -> str:
    raw = header_val.strip()
    if not raw:
        return ""
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        return (parsed.hostname or "").lower()
    if raw.startswith("[") and "]" in raw:
        return raw[1 : raw.index("]")].lower()
    return raw.split(":", 1)[0].lower()


def _serialize_session_summary(rec: SessionRecord) -> Dict[str, Any]:
    return {
        "id": rec.id,
        "title": rec.title or "Новая сессия",
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "message_count": len(rec.messages),
        "total_cost_usd": round(rec.total_cost_usd, 6),
        "total_steps": rec.total_steps,
        "active_model": rec.active_model,
        "selection_mode": rec.selection_mode,
    }


def _serialize_messages_for_ui(state: AgentState) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for idx, m in enumerate(state.messages):
        if m.role == "system":
            continue
        text = extract_user_prompt_text(m.content) if m.role == "user" else m.content
        items.append({
            "index": idx,
            "role": m.role,
            "content": text,
            "raw_content": m.content,
            "name": m.name or "",
            "tool_call_id": m.tool_call_id or "",
            "tool_calls": [
                {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                for tc in (m.tool_calls or [])
            ],
            "has_images": bool(m.images),
            "images_count": len(m.images or []),
        })
    return items


class WebAppState:
    """Разделяемое потокобезопасное состояние между HTTP-обработчиками и AgentLoop."""

    def __init__(
        self,
        root: Path,
        cfg: VazirConfig,
        router: ModelRouter,
        lsp: LSPManager,
        loop: AgentLoop,
        state: Optional[AgentState] = None,
        *,
        token: Optional[str] = None,
        session_ref: Optional[Dict[str, Optional[SessionRecord]]] = None,
    ) -> None:
        self.root = root.resolve()
        self.cfg = cfg
        self.router = router
        self.lsp = lsp
        self.loop = loop
        self.state: AgentState = state or AgentState(
            messages=[LLMMessage(role="system", content=loop._build_system_prompt())],
            prompt_mode=cfg.prompts.active_prompt,
        )
        self.token = token or secrets.token_urlsafe(32)
        self.session_mgr = SessionManager(self.root)
        self.session_ref: Dict[str, Optional[SessionRecord]] = (
            session_ref if session_ref is not None else {"record": None}
        )
        self.static_dir = get_web_static_dir()

        self._clients_lock = threading.Lock()
        self._clients: List[queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]] = []
        self._run_lock = threading.Lock()
        self._busy = False
        self._cancel_event = threading.Event()
        self._confirm_lock = threading.Lock()
        self._pending_confirm: Optional[Dict[str, Any]] = None
        self._confirm_seq = 0
        self._file_ops: Dict[str, str] = {}
        self._live_step: str = ""
        self._lsp_cache: Optional[Tuple[float, Dict[str, List[str]]]] = None
        self._prev_callbacks = (
            loop.on_event,
            loop.on_token,
            loop.on_thinking,
            loop.confirm_fn,
            loop.edit_confirm_fn,
        )
        self._install_loop_hooks()

    def _install_loop_hooks(self) -> None:
        self.loop.on_event = self._on_loop_event
        self.loop.on_token = lambda chunk: self.broadcast("token", {"text": chunk})
        self.loop.on_thinking = lambda chunk: self.broadcast("thinking", {"text": chunk})
        self.loop.confirm_fn = self._confirm_command
        self.loop.edit_confirm_fn = self._confirm_edit

    def restore_loop_hooks(self) -> None:
        ev, tok, thk, cf, ecf = self._prev_callbacks
        self.loop.on_event = ev
        self.loop.on_token = tok
        self.loop.on_thinking = thk
        self.loop.confirm_fn = cf
        self.loop.edit_confirm_fn = ecf

    def cached_lsp_servers(self) -> Dict[str, List[str]]:
        now = time.monotonic()
        if self._lsp_cache is not None and (now - self._lsp_cache[0]) < 60.0:
            return self._lsp_cache[1]
        servers = self.lsp.available_servers()
        self._lsp_cache = (now, servers)
        return servers

    def subscribe(self) -> queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]:
        q: queue.Queue[Optional[Tuple[str, Dict[str, Any]]]] = queue.Queue(maxsize=2000)
        with self._clients_lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[Optional[Tuple[str, Dict[str, Any]]]]) -> None:
        with self._clients_lock:
            if q in self._clients:
                self._clients.remove(q)

    def broadcast(self, event: str, data: Dict[str, Any]) -> None:
        with self._clients_lock:
            clients = list(self._clients)
        for q in clients:
            try:
                q.put_nowait((event, data))
            except queue.Full:
                pass

    def close_streams(self) -> None:
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for q in clients:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass

    def _on_loop_event(self, kind: str, message: str) -> None:
        if kind == "tool_call":
            self._live_step = message.strip().splitlines()[0][:72]
            self.broadcast("tool_call", {"message": message, "live_step": self._live_step})
        elif kind == "tool_result":
            self._live_step = "Анализирую результат..."
            self.broadcast("tool_result", {
                "message": message,
                "ok": ": FAIL" not in message and not message.endswith("FAIL"),
                "live_step": self._live_step,
            })
        elif kind == "diff":
            file_path = ""
            for ln in message.splitlines()[:5]:
                if ln.startswith("+++ "):
                    raw_p = ln[4:].strip()
                    file_path = raw_p[2:] if raw_p.startswith("b/") else raw_p
                    break
            if file_path and file_path != "/dev/null":
                self._file_ops[file_path] = "modified"
            self.broadcast("diff", {"diff": message, "path": file_path})
        elif kind == "plan":
            self.broadcast("plan", {"message": message, "items": list(self.state.plan_items)})
        elif kind == "taint":
            tainted = message.strip() not in ("0", "false", "off", "")
            self.broadcast("state", self.snapshot_status())
            if tainted:
                self.broadcast("taint", {"untrusted_external": True})
        elif kind in ("budget", "limit", "cancelled"):
            self.broadcast("error", {"message": message, "kind": kind})
        elif kind in ("thinking_start", "thinking_end", "thinking_stream_end", "stream_end"):
            if kind == "thinking_start":
                self._live_step = "Размышляю..."
            elif kind in ("thinking_end", "thinking_stream_end"):
                self._live_step = "Формулирую ответ..."
            self.broadcast(kind, {"message": message, "live_step": self._live_step})
        else:
            self.broadcast("tool_result", {"message": f"[{kind}] {message}", "ok": True})

    def _request_confirm(self, kind: str, title: str, detail: str = "") -> str:
        evt = threading.Event()
        with self._confirm_lock:
            self._confirm_seq += 1
            cid = f"c_{self._confirm_seq}"
            rec: Dict[str, Any] = {
                "id": cid,
                "kind": kind,
                "title": title,
                "detail": detail,
                "event": evt,
                "choice": "deny",
            }
            self._pending_confirm = rec
        self.broadcast("confirm_request", {
            "id": cid,
            "kind": kind,
            "title": title,
            "detail": detail,
            "tainted": bool(self.state.untrusted_external),
        })
        # Ждём ответ пользователя или отмену задачи (таймаут 5 мин).
        deadline = time.monotonic() + 300
        while not evt.is_set() and not self._cancel_event.is_set() and time.monotonic() < deadline:
            evt.wait(timeout=0.2)
        with self._confirm_lock:
            choice = str(rec.get("choice", "deny"))
            if self._pending_confirm is rec:
                self._pending_confirm = None
        return choice

    def _confirm_command(self, cmd: str) -> bool:
        choice = self._request_confirm("command", cmd)
        return choice in ("allow", "allow_all")

    def _confirm_edit(self, summary: str, diff_text: str) -> str:
        choice = self._request_confirm("edit", summary, diff_text)
        if choice == "allow_all":
            return "allow_all"
        if choice == "allow":
            return "allow"
        return "skip"

    def resolve_confirm(self, choice: str, confirm_id: Optional[str] = None) -> Tuple[bool, str]:
        norm = choice.strip().lower()
        if norm not in ("allow", "deny", "allow_all"):
            return False, "choice должен быть allow, deny или allow_all"
        if norm == "allow_all" and self.state.untrusted_external:
            return False, "Сессионное доверие отключено: обнаружен внешний непроверенный веб-контент"
        with self._confirm_lock:
            rec = self._pending_confirm
            if rec is None:
                return False, "Нет активного запроса подтверждения."
            if confirm_id and rec["id"] != confirm_id:
                return False, "Несовпадающий идентификатор подтверждения."
            rec["choice"] = norm
            rec["event"].set()
        return True, f"Подтверждение: {norm}"

    def snapshot_status(self) -> Dict[str, Any]:
        st = self.state
        ctx_tokens = 0
        for m in st.messages:
            ctx_tokens += estimate_tokens(m.content) + 4
        budget_tok = self.loop._effective_context_budget()
        rec = self.session_ref.get("record")
        touched: Dict[str, str] = dict(self._file_ops)
        for p in st.modified_files:
            touched.setdefault(p, "modified")
        for p, _, _ in list(st.read_cache.keys()):
            touched.setdefault(p, "read")
        return {
            "busy": self._busy,
            "access_level": self.loop.access_level,
            "plan_mode": bool(self.loop.plan_mode or st.plan_mode),
            "confirm_edits": bool(self.loop.confirm_edits),
            "untrusted_external": bool(st.untrusted_external),
            "thinking_level": self.router.thinking_level,
            "selection_mode": self.router.selection_mode,
            "active_model": self.router.active_model or "",
            "allow_fallback": bool(self.router.allow_fallback),
            "active_prompt": st.prompt_mode or self.cfg.prompts.active_prompt,
            "session_id": rec.id if rec is not None else "",
            "session_title": rec.title if rec is not None else "Новая сессия",
            "project_name": self.root.name,
            "context_tokens": ctx_tokens,
            "context_budget": budget_tok,
            "total_cost_usd": round(st.total_cost_usd, 6),
            "max_cost_usd": self.cfg.budget.max_cost_usd,
            "total_steps": st.total_steps,
            "total_input_tokens": st.total_input_tokens,
            "total_output_tokens": st.total_output_tokens,
            "total_cached_tokens": st.total_cached_tokens,
            "total_thinking_tokens": st.total_thinking_tokens,
            "last_model": st.last_model or "",
            "undo_available": bool(st.undo_stack),
            "live_step": self._live_step if self._busy else "",
            "plan_items": list(st.plan_items),
            "files": [{"path": k, "op": v} for k, v in sorted(touched.items())],
            "tasks": self.loop.bg_tasks.list_tasks(),
        }

    def persist_session(self) -> SessionRecord:
        rec = self.session_ref.get("record")
        if rec is None:
            rec = self.session_mgr.create_session(
                selection_mode=self.router.selection_mode,
                active_model=self.router.active_model,
                prompt_mode=self.state.prompt_mode or self.cfg.prompts.active_prompt,
            )
            self.session_ref["record"] = rec
        state_to_session(rec, self.state, self.router, self.cfg)
        self.session_mgr.save(rec)
        return rec

    def start_chat(self, message: str, *, images: Optional[List[Dict[str, str]]] = None) -> Tuple[bool, str]:
        with self._run_lock:
            if self._busy:
                return False, "Агент уже выполняет задачу."
            self._busy = True
            self._live_step = "Отправка запроса..."
            self._cancel_event = threading.Event()

        def _worker() -> None:
            try:
                self.broadcast("state", self.snapshot_status())
                if images:
                    clean_imgs = [
                        {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
                        for im in images[:4]
                        if isinstance(im, dict) and im.get("data")
                    ]
                    if clean_imgs:
                        self.state.messages.append(
                            LLMMessage(role="user", content="[Прикреплённое изображение]", images=clean_imgs)
                        )
                answer, _ = self.loop.run(
                    message,
                    state=self.state,
                    cancel_event=self._cancel_event,
                )
                rec = self.persist_session()
                self.broadcast("done", {
                    "answer": answer,
                    "session_id": rec.id,
                    "status": self.snapshot_status(),
                    "messages": _serialize_messages_for_ui(self.state),
                })
            except TaskCancelled:
                if len(self.state.messages) > 1:
                    self.persist_session()
                self.broadcast("done", {
                    "answer": "Задача остановлена пользователем.",
                    "cancelled": True,
                    "status": self.snapshot_status(),
                    "messages": _serialize_messages_for_ui(self.state),
                })
            except RouterError as exc:
                self.broadcast("error", {"message": str(exc)})
            except Exception as exc:
                self.broadcast("error", {"message": f"Внутренняя ошибка: {exc}"})
            finally:
                with self._run_lock:
                    self._busy = False
                    self._live_step = ""
                self.broadcast("state", self.snapshot_status())

        threading.Thread(target=_worker, daemon=True, name="vazir-web-agent").start()
        return True, "started"

    def cancel_chat(self) -> None:
        self._cancel_event.set()
        with self._confirm_lock:
            if self._pending_confirm is not None:
                self._pending_confirm["choice"] = "deny"
                self._pending_confirm["event"].set()


def _make_handler(app: WebAppState) -> type[BaseHTTPRequestHandler]:
    class _VazirWebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(
            self,
            code: int,
            body: bytes,
            content_type: str,
            *,
            set_cookie: Optional[str] = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> Tuple[bool, Dict[str, Any]]:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                return False, {}
            if length < 0 or length > _MAX_BODY_BYTES:
                return False, {}
            if length == 0:
                return True, {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return False, {}
            return (True, data) if isinstance(data, dict) else (False, {})

        def _check_origin_and_host(self) -> bool:
            host_hdr = self.headers.get("Host", "")
            if host_hdr and _extract_hostname(host_hdr) not in _ALLOWED_LOCAL_HOSTS:
                return False
            origin_hdr = self.headers.get("Origin", "")
            if origin_hdr and _extract_hostname(origin_hdr) not in _ALLOWED_LOCAL_HOSTS:
                return False
            return True

        def _extract_token(self, query: Dict[str, List[str]]) -> str:
            hdr_tok = self.headers.get("X-Vazir-Token", "").strip()
            if hdr_tok:
                return hdr_tok
            q_tok = (query.get("token") or [""])[0].strip()
            if q_tok:
                return q_tok
            cookie_hdr = self.headers.get("Cookie", "")
            if cookie_hdr:
                jar = SimpleCookie()
                try:
                    jar.load(cookie_hdr)
                except Exception:
                    return ""
                morsel = jar.get(_COOKIE_NAME)
                if morsel is not None:
                    return morsel.value
            return ""

        def _authorize(self, query: Dict[str, List[str]]) -> bool:
            if not self._check_origin_and_host():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden host/origin"})
                return False
            provided = self._extract_token(query)
            if not provided or not secrets.compare_digest(provided, app.token):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid or missing token"})
                return False
            return True

        def _serve_static(self, rel_path: str, query: Dict[str, List[str]]) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (app.static_dir / clean).resolve()
            try:
                target.relative_to(app.static_dir.resolve())
            except ValueError:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Forbidden path"})
                return
            if not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Static file not found: {clean}"})
                return
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif target.suffix == ".css":
                ctype = "text/css; charset=utf-8"
            elif target.suffix == ".html":
                ctype = "text/html; charset=utf-8"
            elif target.suffix == ".svg":
                ctype = "image/svg+xml"
            elif target.suffix == ".ico":
                ctype = "image/x-icon"
            elif target.suffix == ".png":
                ctype = "image/png"
            elif not ctype:
                ctype = "application/octet-stream"
            cookie_val = None
            if target.suffix == ".html" and (query.get("token") or [""])[0]:
                cookie_val = f"{_COOKIE_NAME}={app.token}; HttpOnly; SameSite=Strict; Path=/"
            payload = (
                _render_html_with_includes(app.static_dir.resolve(), target)
                if target.suffix == ".html"
                else target.read_bytes()
            )
            self._send_bytes(HTTPStatus.OK, payload, ctype, set_cookie=cookie_val)

        def _handle_sse(self) -> None:
            q = app.subscribe()
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                # Первое событие — мгновенный снимок состояния.
                init_payload = json.dumps(app.snapshot_status(), ensure_ascii=False)
                self.wfile.write(f"event: state\ndata: {init_payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        item = q.get(timeout=15.0)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if item is None:
                        break
                    evt_name, data = item
                    payload = json.dumps(data, ensure_ascii=False)
                    self.wfile.write(f"event: {evt_name}\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                app.unsubscribe(q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if not self._authorize(query):
                return

            if path == "/api/stream":
                self._handle_sse()
                return
            if path == "/api/state":
                self._send_json(HTTPStatus.OK, {"ok": True, **app.snapshot_status()})
                return
            if path == "/api/messages":
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "messages": _serialize_messages_for_ui(app.state),
                    "status": app.snapshot_status(),
                })
                return
            if path == "/api/sessions":
                items = [_serialize_session_summary(r) for r in app.session_mgr.list_sessions()]
                cur = app.session_ref.get("record")
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "active_id": cur.id if cur is not None else "",
                    "sessions": items,
                })
                return
            if path.startswith("/api/sessions/"):
                rest = path.split("/api/sessions/", 1)[1].strip("/")
                if rest.endswith("/export"):
                    sid = rest[: -len("/export")].strip("/")
                    fmt = ((query.get("format") or ["md"])[0]).strip().lower()
                    if fmt not in ("md", "json"):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "format должен быть md или json"})
                        return
                    if sid == "current":
                        cur_rec = app.session_ref.get("record")
                        rec = SessionRecord(
                            id=cur_rec.id if cur_rec is not None else time.strftime("%Y%m%d_%H%M%S"),
                            title=cur_rec.title if cur_rec is not None else "Текущая сессия",
                            created_at=cur_rec.created_at if cur_rec is not None else "",
                            updated_at=cur_rec.updated_at if cur_rec is not None else "",
                        )
                        state_to_session(rec, app.state, app.router, app.cfg)
                    else:
                        rec = app.session_mgr.load(sid)
                        if rec is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Session not found"})
                            return
                    if fmt == "json":
                        content = json.dumps({
                            "id": rec.id,
                            "title": rec.title,
                            "created_at": rec.created_at,
                            "updated_at": rec.updated_at,
                            "active_model": rec.active_model,
                            "selection_mode": rec.selection_mode,
                            "total_steps": rec.total_steps,
                            "total_input_tokens": rec.total_input_tokens,
                            "total_output_tokens": rec.total_output_tokens,
                            "total_cached_tokens": rec.total_cached_tokens,
                            "total_thinking_tokens": rec.total_thinking_tokens,
                            "total_cost_usd": rec.total_cost_usd,
                            "modified_files": rec.modified_files,
                            "messages": rec.messages,
                        }, indent=2, ensure_ascii=False)
                    else:
                        content = session_to_markdown(rec)
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "format": fmt,
                        "filename": f"vazir_session_{rec.id}.{fmt}",
                        "content": content,
                    })
                    return
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                rec = app.session_mgr.load(rest)
                if rec is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Session not found"})
                    return
                if rec.active_model:
                    app.router.select_model(rec.active_model)
                elif rec.selection_mode:
                    app.router.set_selection_mode(rec.selection_mode)
                app.cfg.selection_mode = app.router.selection_mode
                app.cfg.active_model = app.router.active_model
                if rec.prompt_mode in PROMPT_MODES:
                    app.cfg.prompts.active_prompt = rec.prompt_mode
                loaded = session_to_state(rec, app.loop._build_system_prompt())
                app.state = loaded
                app.session_ref["record"] = rec
                app._file_ops.clear()
                app.loop.plan_mode = loaded.plan_mode
                if loaded.thinking_level in THINKING_LEVELS:
                    app.router.set_thinking_level(loaded.thinking_level)
                    app.cfg.thinking_level = loaded.thinking_level
                app.loop.refresh_system_prompt(app.state)
                app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "session": _serialize_session_summary(rec),
                    "messages": _serialize_messages_for_ui(app.state),
                    "status": app.snapshot_status(),
                })
                return
            if path == "/api/models":
                rows, missing = app.router.model_table_data()
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "models": rows,
                    "missing": missing,
                    "active_model": app.router.active_model or "",
                    "selection_mode": app.router.selection_mode,
                    "allow_fallback": app.router.allow_fallback,
                    "thinking_level": app.router.thinking_level,
                })
                return
            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "settings": {
                        "access_level": app.loop.access_level,
                        "access_levels": list(ACCESS_LEVELS),
                        "plan_mode": bool(app.loop.plan_mode or app.state.plan_mode),
                        "confirm_edits": bool(app.loop.confirm_edits),
                        "thinking_level": app.router.thinking_level,
                        "thinking_levels": list(THINKING_LEVELS),
                        "selection_mode": app.router.selection_mode,
                        "selection_modes": list(MODEL_SELECTION_MODES),
                        "allow_fallback": bool(app.router.allow_fallback),
                        "active_prompt": app.cfg.prompts.active_prompt,
                        "prompt_modes": list(PROMPT_MODES),
                        "max_steps": app.cfg.budget.max_steps,
                        "max_cost_usd": app.cfg.budget.max_cost_usd,
                        "untrusted_external": bool(app.state.untrusted_external),
                    },
                })
                return
            if path == "/api/settings/full":
                rows, missing = app.router.model_table_data()
                model_details = [
                    {
                        "name": m.name,
                        "provider": m.provider,
                        "model": m.model,
                        "tier": m.tier,
                        "enabled": m.enabled,
                        "context_window": m.context_window,
                        "cost_per_1k_input": m.cost_per_1k_input,
                        "cost_per_1k_output": m.cost_per_1k_output,
                        "has_key": bool(m.resolve_api_key()) if m.provider != "ollama" else True,
                        "cooldown_remaining": app.router.cooldown_remaining(m.name),
                    }
                    for m in app.cfg.models
                ]
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "routing": {
                        "selection_mode": app.router.selection_mode,
                        "selection_modes": list(MODEL_SELECTION_MODES),
                        "active_model": app.router.active_model or "",
                        "allow_fallback": bool(app.router.allow_fallback),
                        "thinking_level": app.router.thinking_level,
                        "thinking_levels": list(THINKING_LEVELS),
                        "cooldown_sec": app.cfg.cooldown_sec,
                    },
                    "budget": {
                        "max_steps": app.cfg.budget.max_steps,
                        "max_cost_usd": app.cfg.budget.max_cost_usd,
                        "budget_warn_ratio": app.cfg.budget.budget_warn_ratio,
                        "max_context_tokens": app.cfg.budget.max_context_tokens,
                        "max_tool_output_chars": app.cfg.budget.max_tool_output_chars,
                    },
                    "project": {
                        "access_level": app.loop.access_level,
                        "access_levels": list(ACCESS_LEVELS),
                        "plan_mode": bool(app.loop.plan_mode or app.state.plan_mode),
                        "confirm_edits": bool(app.loop.confirm_edits),
                        "auto_lsp_check": bool(app.cfg.project.auto_lsp_check),
                        "auto_context_map": bool(app.cfg.project.auto_context_map),
                        "notes_enabled": bool(app.cfg.project.notes_enabled),
                        "allow_local_net": bool(app.cfg.project.allow_local_net),
                        "command_timeout": app.cfg.project.command_timeout,
                        "verification_commands": list(app.cfg.project.verification_commands),
                        "safe_command_prefixes": sorted(app.cfg.project.safe_command_prefixes),
                        "denied_command_patterns": sorted(app.cfg.project.denied_command_patterns),
                    },
                    "prompts": {
                        "active_prompt": app.cfg.prompts.active_prompt,
                        "prompt_modes": list(PROMPT_MODES),
                        "custom_prompt": app.cfg.prompts.custom_prompt,
                        "effective_prompt": app.loop._build_system_prompt(app.state),
                    },
                    "ui": {
                        "submit_key": app.cfg.ui.submit_key,
                        "auto_save_model": bool(app.cfg.ui.auto_save_model),
                        "terminal_title": bool(app.cfg.ui.terminal_title),
                        "notify_on_complete": bool(app.cfg.ui.notify_on_complete),
                        "notify_threshold_sec": app.cfg.ui.notify_threshold_sec,
                        "show_logo": bool(app.cfg.ui.show_logo),
                    },
                    "models": rows,
                    "model_details": model_details,
                    "missing": missing,
                    "tools": {
                        "mcp": app.loop.mcp.status_rows(),
                        "lsp": [
                            {"lang": lang, "cmd": " ".join(cmd)}
                            for lang, cmd in sorted(app.cached_lsp_servers().items())
                        ],
                        "skills": [
                            {"name": s.name, "source": s.source, "description": s.description}
                            for _, s in sorted(app.loop.extensions.skills.items())
                        ],
                        "commands": [
                            {"name": f"/{n}", "source": c.source, "description": c.description}
                            for n, c in sorted(app.loop.extensions.commands.items())
                        ],
                        "extensions": [
                            {
                                "name": e.name,
                                "version": e.version,
                                "source": e.source,
                                "enabled": e.enabled,
                                "description": e.description,
                            }
                            for e in app.loop.extensions.extensions
                        ],
                    },
                })
                return
            if path == "/api/notes":
                self._send_json(HTTPStatus.OK, {"ok": True, "content": load_notes(app.root)})
                return
            if path == "/api/git/status":
                ok_s, summary = GitDetector.get_status_summary(app.root)
                changed = GitDetector.get_changed_files(app.root) or []
                ok_st, staged_diff = GitDetector.get_diff(app.root, staged=True)
                has_staged = ok_st and staged_diff != "Изменений (diff) нет."
                self._send_json(HTTPStatus.OK if ok_s else HTTPStatus.BAD_REQUEST, {
                    "ok": ok_s,
                    "summary": summary,
                    "changed": changed,
                    "has_staged": has_staged,
                    "staged_diff": staged_diff if has_staged else "",
                })
                return
            if path == "/api/checkpoints":
                cps = SafetyManager.list_checkpoints(app.root)
                self._send_json(HTTPStatus.OK, {"ok": True, "checkpoints": list(reversed(cps))})
                return
            if path == "/api/tasks":
                self._send_json(HTTPStatus.OK, {"ok": True, "tasks": app.loop.bg_tasks.list_tasks()})
                return
            if path == "/api/diff":
                file_q = (query.get("path") or [""])[0]
                ok, out = GitDetector.get_diff(app.root, path=file_q)
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "diff": out})
                return
            if path == "/api/file":
                rel = (query.get("path") or [""])[0]
                if not rel:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing path"})
                    return
                ok, content = read_file(app.root, rel, max_lines=600)
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND,
                    {"ok": ok, "path": rel, "content": content},
                )
                return
            if path == "/api/files":
                q_pref = ((query.get("q") or [""])[0]).lower()
                entries, _ = collect_files(app.root, all_files=True, max_files=500)
                files = [e.rel for e in entries if not q_pref or q_pref in e.rel.lower()][:200]
                self._send_json(HTTPStatus.OK, {"ok": True, "files": files})
                return
            if path.startswith("/api/"):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"})
                return
            self._serve_static(path, query)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if not self._authorize(query):
                return
            ok_json, data = self._read_json()
            if not ok_json:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body"})
                return

            if path == "/api/chat":
                msg = str(data.get("message", "") or "").strip()
                imgs = data.get("images") if isinstance(data.get("images"), list) else None
                if not msg and not imgs:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Empty message"})
                    return
                ok, status_msg = app.start_chat(msg or "Проанализируй прикреплённое изображение.", images=imgs)
                code = HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT
                self._send_json(code, {"ok": ok, "status": status_msg})
                return
            if path == "/api/cancel":
                app.cancel_chat()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/confirm":
                ok, msg = app.resolve_confirm(str(data.get("choice", "")), data.get("id"))
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg})
                return
            if path == "/api/sessions/new":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                title = str(data.get("title", "") or "Новая сессия").strip()
                app.state = AgentState(
                    messages=[LLMMessage(role="system", content=app.loop._build_system_prompt())],
                    prompt_mode=app.cfg.prompts.active_prompt,
                    thinking_level=app.router.thinking_level,
                    plan_mode=app.loop.plan_mode,
                )
                rec = app.session_mgr.create_session(
                    title=title,
                    selection_mode=app.router.selection_mode,
                    active_model=app.router.active_model,
                    prompt_mode=app.cfg.prompts.active_prompt,
                )
                app.session_ref["record"] = rec
                app._file_ops.clear()
                app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "session": _serialize_session_summary(rec),
                    "messages": [],
                    "status": app.snapshot_status(),
                })
                return
            if path == "/api/sessions/fork":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                raw_idx = data.get("message_index")
                src_sid = str(data.get("session_id", "") or "").strip()
                src_messages = app.state.messages
                if src_sid:
                    src_rec = app.session_mgr.load(src_sid)
                    if src_rec is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Source session not found"})
                        return
                    src_messages = session_to_state(src_rec, app.loop._build_system_prompt()).messages
                try:
                    cut_idx = int(raw_idx) if raw_idx is not None else len(src_messages) - 1
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid message_index"})
                    return
                cut_idx = max(0, min(len(src_messages) - 1, cut_idx))
                forked_msgs = list(src_messages[: cut_idx + 1])
                if not forked_msgs or forked_msgs[0].role != "system":
                    forked_msgs.insert(0, LLMMessage(role="system", content=app.loop._build_system_prompt()))
                fork_state = AgentState(
                    messages=forked_msgs,
                    prompt_mode=app.state.prompt_mode or app.cfg.prompts.active_prompt,
                    thinking_level=app.router.thinking_level,
                    plan_mode=app.loop.plan_mode,
                )
                base_title = (app.session_ref["record"].title if app.session_ref.get("record") else "Сессия")
                fork_title = f"Fork: {base_title[:24]}"
                new_rec = app.session_mgr.create_session(
                    title=fork_title,
                    selection_mode=app.router.selection_mode,
                    active_model=app.router.active_model,
                    prompt_mode=fork_state.prompt_mode,
                )
                state_to_session(new_rec, fork_state, app.router, app.cfg)
                new_rec.title = fork_title
                app.session_mgr.save(new_rec)
                app.state = fork_state
                app.session_ref["record"] = new_rec
                app._file_ops.clear()
                app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "session": _serialize_session_summary(new_rec),
                    "messages": _serialize_messages_for_ui(app.state),
                    "status": app.snapshot_status(),
                })
                return
            if path == "/api/models/select":
                target = str(data.get("model", "") or "").strip()
                if not target:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing model"})
                    return
                ok, msg = app.router.select_model(target)
                if ok:
                    app.cfg.selection_mode = app.router.selection_mode
                    app.cfg.active_model = app.router.active_model
                    if app.cfg.ui.auto_save_model:
                        save_models_config(app.cfg)
                    app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg, "status": app.snapshot_status()})
                return
            if path == "/api/doctor/ping":
                checks = run_doctor(app.root, app.cfg, app.router, app.lsp, ping=True)
                self._send_json(HTTPStatus.OK, {
                    "ok": not any(c.status == "ERR" for c in checks),
                    "checks": [{"status": c.status, "category": c.category, "message": c.message} for c in checks],
                })
                return
            if path == "/api/settings":
                applied: List[str] = []
                errors: List[str] = []
                if "access_level" in data:
                    lvl = str(data["access_level"]).strip().lower()
                    if lvl in ACCESS_LEVELS:
                        app.loop.access_level = lvl
                        app.cfg.project.access_level = lvl
                        app.loop.refresh_system_prompt(app.state)
                        applied.append(f"access_level={lvl}")
                    else:
                        errors.append(f"Invalid access_level: {lvl}")
                if "plan_mode" in data:
                    pm = bool(data["plan_mode"])
                    app.loop.plan_mode = pm
                    app.state.plan_mode = pm
                    app.loop.refresh_system_prompt(app.state)
                    applied.append(f"plan_mode={pm}")
                if data.get("untaint"):
                    app.state.untrusted_external = False
                    applied.append("untaint=true")

                class _NoopUI:
                    def configure(self, _cfg: Any) -> None:
                        return

                noop_ui: Any = _NoopUI()
                for k, v in data.items():
                    if k in ("access_level", "plan_mode", "untaint", "persist"):
                        continue
                    val_str = ("on" if v else "off") if isinstance(v, bool) else str(v)
                    ok_s, msg_s = apply_setting(
                        k,
                        val_str,
                        app.cfg,
                        app.router,
                        app.loop,
                        app.state,
                        noop_ui,
                        persist=bool(data.get("persist", False)),
                    )
                    if ok_s:
                        applied.append(msg_s)
                    else:
                        errors.append(msg_s)
                app.broadcast("state", app.snapshot_status())
                self._send_json(
                    HTTPStatus.OK if not errors else HTTPStatus.BAD_REQUEST,
                    {"ok": not errors, "applied": applied, "errors": errors, "status": app.snapshot_status()},
                )
                return
            if path == "/api/undo":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                ok, msg = app.loop.undo_last_task(app.state)
                if ok:
                    app._file_ops.clear()
                    if app.session_ref.get("record") is not None:
                        app.persist_session()
                    app.broadcast("state", app.snapshot_status())
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    {"ok": ok, "message": msg, "status": app.snapshot_status()},
                )
                return
            if path == "/api/compact":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                ok, msg = app.loop.compact_history(app.state)
                if ok:
                    if app.session_ref.get("record") is not None:
                        app.persist_session()
                    app.broadcast("state", app.snapshot_status())
                self._send_json(
                    HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    {
                        "ok": ok,
                        "message": msg,
                        "status": app.snapshot_status(),
                        "messages": _serialize_messages_for_ui(app.state),
                    },
                )
                return
            if path == "/api/checkpoints/restore":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                cp_id = str(data.get("checkpoint_id", "") or "").strip() or None
                rel_path = str(data.get("path", "") or "").strip()
                if rel_path:
                    target_chk = resolve_inside(app.root, rel_path)
                    if target_chk is None:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid path"})
                        return
                    ok, msg = SafetyManager.restore_file(app.root, rel_path, cp_id)
                elif cp_id:
                    ok, msg = SafetyManager.rewind_to(app.root, cp_id)
                else:
                    ok, msg = SafetyManager.rollback(app.root)
                if ok:
                    app.state.read_cache.clear()
                    app.state.file_read_versions.clear()
                    app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg, "status": app.snapshot_status()})
                return
            if path == "/api/settings/full":
                persist = bool(data.get("persist", False))
                applied: List[str] = []
                errors: List[str] = []

                class _NoopUI:
                    def configure(self, _cfg: Any) -> None:
                        return

                noop_ui: Any = _NoopUI()
                if "access_level" in data:
                    lvl = str(data["access_level"]).strip().lower()
                    if lvl in ACCESS_LEVELS:
                        app.loop.access_level = lvl
                        app.cfg.project.access_level = lvl
                        applied.append(f"access_level={lvl}")
                    else:
                        errors.append(f"Invalid access_level: {lvl}")
                if "plan_mode" in data:
                    pm = bool(data["plan_mode"])
                    app.loop.plan_mode = pm
                    app.state.plan_mode = pm
                    applied.append(f"plan_mode={pm}")
                if "allow_local_net" in data:
                    app.cfg.project.allow_local_net = bool(data["allow_local_net"])
                    applied.append("allow_local_net")
                if "command_timeout" in data:
                    try:
                        app.cfg.project.command_timeout = max(5, int(data["command_timeout"]))
                        applied.append("command_timeout")
                    except (TypeError, ValueError):
                        errors.append("Invalid command_timeout")
                if "max_context_tokens" in data:
                    try:
                        app.cfg.budget.max_context_tokens = max(4000, int(data["max_context_tokens"]))
                        applied.append("max_context_tokens")
                    except (TypeError, ValueError):
                        errors.append("Invalid max_context_tokens")
                if "max_tool_output_chars" in data:
                    try:
                        app.cfg.budget.max_tool_output_chars = max(500, int(data["max_tool_output_chars"]))
                        applied.append("max_tool_output_chars")
                    except (TypeError, ValueError):
                        errors.append("Invalid max_tool_output_chars")
                if "verification_commands" in data and isinstance(data["verification_commands"], list):
                    app.cfg.project.verification_commands = [
                        str(x).strip() for x in data["verification_commands"] if str(x).strip()
                    ]
                    applied.append("verification_commands")
                if "custom_prompt" in data:
                    app.cfg.prompts.custom_prompt = str(data["custom_prompt"] or "")
                    applied.append("custom_prompt")

                handled = {
                    "persist",
                    "access_level",
                    "plan_mode",
                    "allow_local_net",
                    "command_timeout",
                    "max_context_tokens",
                    "max_tool_output_chars",
                    "verification_commands",
                    "custom_prompt",
                }
                for k, v in data.items():
                    if k in handled:
                        continue
                    val_str = ("on" if v else "off") if isinstance(v, bool) else str(v)
                    ok_s, msg_s = apply_setting(
                        k,
                        val_str,
                        app.cfg,
                        app.router,
                        app.loop,
                        app.state,
                        noop_ui,
                        persist=False,
                    )
                    if ok_s:
                        applied.append(msg_s)
                    else:
                        errors.append(msg_s)
                app.loop.refresh_system_prompt(app.state)
                if persist and not errors:
                    save_models_config(app.cfg)
                    save_cli_config(app.cfg)
                    save_prompts_config(app.cfg)
                app.broadcast("state", app.snapshot_status())
                self._send_json(
                    HTTPStatus.OK if not errors else HTTPStatus.BAD_REQUEST,
                    {"ok": not errors, "applied": applied, "errors": errors, "status": app.snapshot_status()},
                )
                return
            if path == "/api/models/discover":
                ollama_cfg = next((m for m in app.cfg.models if m.provider == "ollama"), None)
                base_url = ollama_cfg.base_url if ollama_cfg else None
                tags = discover_ollama_models(base_url, timeout=1.5)
                added = merge_ollama_models(app.cfg, tags, base_url=base_url) if tags else 0
                if added:
                    app.router.models = list(app.cfg.models)
                    if data.get("persist"):
                        save_models_config(app.cfg)
                rows, _ = app.router.model_table_data()
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "discovered": tags,
                    "added": added,
                    "models": rows,
                })
                return
            if path == "/api/notes":
                if "note" in data:
                    ok_n, msg_n = add_note(app.root, str(data.get("note", "")))
                    if ok_n:
                        app.loop.refresh_system_prompt(app.state)
                    self._send_json(
                        HTTPStatus.OK if ok_n else HTTPStatus.BAD_REQUEST,
                        {"ok": ok_n, "message": msg_n, "content": load_notes(app.root)},
                    )
                    return
                if "content" in data:
                    raw_txt = str(data.get("content", "") or "")
                    if len(raw_txt.encode("utf-8")) > MAX_NOTES_BYTES * 2:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Заметки слишком большие"})
                        return
                    write_text(notes_path(app.root), raw_txt, "\n")
                    app.loop.refresh_system_prompt(app.state)
                    self._send_json(HTTPStatus.OK, {
                        "ok": True,
                        "message": "Заметки сохранены",
                        "content": load_notes(app.root),
                    })
                    return
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Ожидается note или content"})
                return
            if path == "/api/mcp/reload":
                app.loop.reload_extensions()
                app.loop.mcp.discover_tools(force=True, auto_confirm=True)
                app.loop.refresh_system_prompt(app.state)
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "mcp": app.loop.mcp.status_rows(),
                    "skills_count": len(app.loop.extensions.skills),
                    "commands_count": len(app.loop.extensions.commands),
                    "extensions_count": len(app.loop.extensions.extensions),
                })
                return
            if path == "/api/git/commit":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                action = str(data.get("action", "") or "").strip().lower()
                if action == "stage_all":
                    res = subprocess.run(["git", "add", "-A"], cwd=app.root, capture_output=True, encoding="utf-8", errors="replace")
                    ok_g = res.returncode == 0
                    self._send_json(HTTPStatus.OK if ok_g else HTTPStatus.BAD_REQUEST, {
                        "ok": ok_g,
                        "message": (res.stdout or res.stderr or "Изменения добавлены в stage").strip(),
                    })
                    return
                if action == "generate":
                    ok_st, diff_out = GitDetector.get_diff(app.root, staged=True)
                    if not ok_st or diff_out == "Изменений (diff) нет.":
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Нет staged-изменений. Выполните Stage All или git add."})
                        return
                    candidates = app.router.fast_models() or app.router.available_models()
                    if not candidates:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Нет доступных моделей для генерации."})
                        return
                    msgs = [
                        LLMMessage(
                            role="system",
                            content="Generate a concise single-line git commit message (Conventional Commits style, <= 72 chars). Output ONLY the message, no quotes or markdown.",
                        ),
                        LLMMessage(role="user", content=diff_out[:8000]),
                    ]
                    commit_msg = ""
                    for cfg_m in candidates:
                        try:
                            resp = app.router._call_provider(cfg_m, msgs, None, thinking_override="off")
                            raw = resp.content.strip().strip("`").strip('"').strip("'")
                            first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
                            if first_line:
                                commit_msg = first_line[:120]
                                break
                        except Exception:
                            continue
                    if not commit_msg:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Не удалось сгенерировать сообщение коммита."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": commit_msg})
                    return
                if action == "commit":
                    commit_msg = str(data.get("message", "") or "").strip()
                    if not commit_msg:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Пустое сообщение коммита"})
                        return
                    res = subprocess.run(["git", "commit", "-m", commit_msg], cwd=app.root, capture_output=True, encoding="utf-8", errors="replace")
                    out_txt = (res.stdout or res.stderr or "").strip()
                    ok_c = res.returncode == 0
                    self._send_json(HTTPStatus.OK if ok_c else HTTPStatus.BAD_REQUEST, {
                        "ok": ok_c,
                        "message": out_txt or f"Коммит создан: {commit_msg}",
                    })
                    return
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Unknown git action"})
                return
            if path == "/api/retry":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                last_user_idx: Optional[int] = None
                last_prompt = ""
                for idx in range(len(app.state.messages) - 1, 0, -1):
                    m = app.state.messages[idx]
                    if m.role == "user":
                        cleaned = extract_user_prompt_text(m.content)
                        if cleaned and not cleaned.startswith("Verification failed.") and not m.content.startswith("[Сводка ранних шагов"):
                            last_user_idx = idx
                            last_prompt = cleaned
                            break
                if last_user_idx is None or not last_prompt:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Нет пользовательского запроса для повтора."})
                    return
                if app.state.undo_stack:
                    app.loop.undo_last_task(app.state)
                del app.state.messages[last_user_idx:]
                app.state.read_cache.clear()
                app.state.file_read_versions.clear()
                app._file_ops.clear()
                ok_r, status_r = app.start_chat(last_prompt)
                self._send_json(
                    HTTPStatus.ACCEPTED if ok_r else HTTPStatus.CONFLICT,
                    {
                        "ok": ok_r,
                        "prompt": last_prompt,
                        "status": status_r,
                        "messages": _serialize_messages_for_ui(app.state),
                    },
                )
                return
            if path.startswith("/api/tasks/") and path.endswith("/stop"):
                tid = path[len("/api/tasks/") : -len("/stop")].strip("/")
                ok, msg = app.loop.bg_tasks.stop_task(tid, app.root, access_level=app.loop.access_level)
                app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok, "message": msg})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"})

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if not self._authorize(query):
                return
            ok_json, data = self._read_json()
            if not ok_json:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body"})
                return
            if path.startswith("/api/sessions/"):
                sid = path.split("/api/sessions/", 1)[1].strip("/")
                title = str(data.get("title", "") or "").strip()
                if not title:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Empty title"})
                    return
                rec = app.session_mgr.load(sid)
                if rec is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Session not found"})
                    return
                rec.title = title[:80]
                app.session_mgr.save(rec)
                cur = app.session_ref.get("record")
                if cur is not None and cur.id == sid:
                    cur.title = rec.title
                    app.broadcast("state", app.snapshot_status())
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "session": _serialize_session_summary(rec),
                    "status": app.snapshot_status(),
                })
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if not self._authorize(query):
                return
            if path.startswith("/api/sessions/"):
                sid = path.split("/api/sessions/", 1)[1].strip("/")
                ok = app.session_mgr.delete(sid)
                if ok and app.session_ref.get("record") is not None and app.session_ref["record"].id == sid:
                    app.session_ref["record"] = None
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"})

    return _VazirWebHandler


def create_web_server(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    state: Optional[AgentState] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: Optional[str] = None,
    session_ref: Optional[Dict[str, Optional[SessionRecord]]] = None,
) -> Tuple[ThreadingHTTPServer, WebAppState, str]:
    """Создаёт настроенный ThreadingHTTPServer, WebAppState и URL с токеном."""
    app = WebAppState(
        root,
        cfg,
        router,
        lsp,
        loop,
        state,
        token=token,
        session_ref=session_ref,
    )
    server = ThreadingHTTPServer((host, port), _make_handler(app))
    server.daemon_threads = True
    actual_host, actual_port = server.server_address[:2]
    url = f"http://{actual_host}:{actual_port}/?token={app.token}"
    return server, app, url


def start_web_server(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    state: Optional[AgentState] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    token: Optional[str] = None,
    session_ref: Optional[Dict[str, Optional[SessionRecord]]] = None,
    daemon: bool = True,
) -> Tuple[ThreadingHTTPServer, str, threading.Thread]:
    """Запускает Web UI сервер в фоновом потоке и опционально открывает браузер."""
    server, _, url = create_web_server(
        root,
        cfg,
        router,
        lsp,
        loop,
        state,
        host=host,
        port=port,
        token=token,
        session_ref=session_ref,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=daemon, name="vazir-web-http")
    thread.start()
    if open_browser:
        webbrowser.open(url)
    return server, url, thread


def run_web_server(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    state: Optional[AgentState] = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    on_ready: Optional[Callable[[str], None]] = None,
) -> int:
    """Блокирующий запуск Web UI сервера для команды `vazir web`."""
    server, app, url = create_web_server(root, cfg, router, lsp, loop, state, host=host, port=port)
    msg = f"vazir Web UI: {url}\nНажмите Ctrl+C для остановки."
    if on_ready is not None:
        on_ready(url)
    else:
        print(msg, flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.cancel_chat()
        app.close_streams()
        app.restore_loop_hooks()
        server.server_close()
        lsp.close_all()
        loop.bg_tasks.stop_all()
        loop.mcp.close_all()
    return 0
