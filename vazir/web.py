"""Локальный Web UI backend для vazir на базе stdlib ThreadingHTTPServer + SSE."""

from __future__ import annotations

import errno
import hashlib
import json
import queue
import re
import secrets
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from vazir.agent.adversarial import run_adversarial_duel
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError, TaskCancelled, ToolCall
from vazir.context.mapper import GitDetector, estimate_tokens
from vazir.core.config import VazirConfig, _atomic_write_text, access_level_label, load_config, user_config_dir
from vazir.core.sessions import (
    SessionManager,
    SessionRecord,
    extract_user_prompt_text,
    state_to_session,
)
from vazir.tools.lsp import LSPManager
from vazir.web_console import SystemTerminalSession
from vazir.web_routes import _CLIENT_DISCONNECT_ERRORS, make_handler as _make_handler

_HTML_INCLUDE_RE = re.compile(r"<!--\s*include:([a-zA-Z0-9_./-]+)\s*-->")
_CRITICAL_SSE_EVENTS = frozenset({"done", "confirm_request", "error", "taint", "backlog", "adversarial"})
_MAX_PREVIEW_DATA_CHARS = 350_000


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


def _diff_key(call: ToolCall) -> str:
    # id вызова у некоторых провайдеров повторяется, поэтому добавляем отпечаток аргументов
    args = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False, default=str)
    return f"diff:{call.id}:{hashlib.sha1(args.encode('utf-8', 'replace')).hexdigest()[:12]}"


def _serialize_session_summary(rec: SessionRecord) -> Dict[str, Any]:
    ws_name = rec.workspace_name or (Path(rec.workspace_path).name if rec.workspace_path else "")
    return {
        "id": rec.id,
        "title": rec.title or "Новая сессия",
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
        "workspace_path": rec.workspace_path,
        "workspace_name": ws_name,
        "message_count": len(rec.messages),
        "total_cost_usd": round(rec.total_cost_usd, 6),
        "total_steps": rec.total_steps,
        "active_model": rec.active_model,
        "selection_mode": rec.selection_mode,
    }


def _serialize_messages_for_ui(
    state: AgentState,
    image_previews: Optional[Dict[str, List[Dict[str, str]]]] = None,
    diffs: Optional[Dict[str, str]] = None,
    ui_events: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    previews = image_previews or {}
    diff_map = diffs or {}
    ev_map = ui_events or {}
    items: List[Dict[str, Any]] = []
    for idx, m in enumerate(state.messages):
        if m.role == "system":
            continue
        text = extract_user_prompt_text(m.content) if m.role == "user" else m.content
        saved_prev = previews.get(str(idx)) or []
        live_prev = [
            {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
            for im in (m.images or [])[:4]
            if isinstance(im, dict) and im.get("data") and len(str(im.get("data", ""))) <= _MAX_PREVIEW_DATA_CHARS
        ]
        imgs_out = live_prev or saved_prev
        tc_list: List[Dict[str, Any]] = []
        for tc in (m.tool_calls or []):
            dk = _diff_key(tc)
            ev_info = ev_map.get(dk) or {}
            tc_list.append({
                "id": tc.id,
                "name": tc.name,
                "arguments": tc.arguments,
                "diff": diff_map.get(dk) or previews.get(dk, ""),
                "label": str(ev_info.get("label", "") or ""),
                "result_label": str(ev_info.get("result_label", "") or ""),
                "result_ok": ev_info.get("result_ok"),
                "sub_logs": list(ev_info.get("sub_logs") or []),
            })
        items.append({
            "index": idx,
            "role": m.role,
            "content": text,
            "raw_content": m.content,
            "name": m.name or "",
            "tool_call_id": m.tool_call_id or "",
            "tool_calls": tc_list,
            "has_images": bool(m.images or imgs_out),
            "images_count": len(m.images or imgs_out),
            "images": imgs_out,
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
        self._clients: List[queue.Queue[Optional[Tuple[int, str, Dict[str, Any]]]]] = []
        self._sse_seq = 0
        self._sse_buffer: Deque[Tuple[int, str, Dict[str, Any]]] = deque(maxlen=250)
        self._run_lock = threading.Lock()
        self._active_runs: Dict[str, Dict[str, Any]] = {}
        self._tls = threading.local()
        self._busy = False
        self._cancel_event = threading.Event()
        self._confirm_lock = threading.Lock()
        self._pending_confirm: Optional[Dict[str, Any]] = None
        self._confirm_seq = 0
        self._file_ops: Dict[str, str] = {}
        self._live_step: str = ""
        self._last_tool_output: str = ""
        self._active_subagents: Dict[str, Dict[str, Any]] = {}
        self._last_turn_interrupted: bool = False
        self._console_lock = threading.Lock()
        self._console_running: bool = False
        self._console_cancel = threading.Event()
        self._console_cwd: Path = self.root
        self.terminal = SystemTerminalSession(
            self.root,
            on_output=lambda chunk: self.broadcast(
                "console",
                {"kind": "data", "data": chunk, "cwd": str(self.terminal.cwd)},
            ),
            on_exit=lambda code: self.broadcast(
                "console",
                {"kind": "exit", "code": code, "running": False},
            ),
        )
        self._lsp_cache: Optional[Tuple[float, Dict[str, List[str]]]] = None
        self._backlog_running: bool = False
        self._backlog_logs: List[Dict[str, str]] = []
        self._backlog_exit_code: Optional[int] = None
        self._prev_callbacks = (
            loop.on_event,
            loop.on_token,
            loop.on_thinking,
            loop.confirm_fn,
            loop.edit_confirm_fn,
        )
        self._install_loop_hooks()

    def _current_event_sid(self) -> str:
        tls_sid = getattr(self._tls, "session_id", "")
        if tls_sid:
            return str(tls_sid)
        rec = self.session_ref.get("record")
        return rec.id if rec is not None else ""

    def _install_loop_hooks(self) -> None:
        self.loop.on_event = self._on_loop_event
        self.loop.on_token = lambda chunk: self.broadcast("token", {"text": chunk, "session_id": self._current_event_sid()})
        self.loop.on_thinking = lambda chunk: self.broadcast("thinking", {"text": chunk, "session_id": self._current_event_sid()})
        self.loop.confirm_fn = self._confirm_command
        self.loop.edit_confirm_fn = self._confirm_edit

    def restore_loop_hooks(self) -> None:
        ev, tok, thk, cf, ecf = self._prev_callbacks
        self.loop.on_event = ev
        self.loop.on_token = tok
        self.loop.on_thinking = thk
        self.loop.confirm_fn = cf
        self.loop.edit_confirm_fn = ecf

    def _preview_path(self, session_id: str) -> Path:
        clean = "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_"))
        return self.session_mgr.dir / f"{clean or 'session'}.previews.json"

    def _diffs_path(self, session_id: str) -> Path:
        clean = "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_"))
        return self.session_mgr.dir / f"{clean or 'session'}.diffs.jsonl"

    def _events_path(self, session_id: str) -> Path:
        clean = "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_"))
        return self.session_mgr.dir / f"{clean or 'session'}.events.jsonl"

    def _adversarial_path(self, session_id: str) -> Path:
        clean = "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_"))
        return self.session_mgr.dir / f"{clean or 'session'}.adversarial.jsonl"

    def save_adversarial_event(self, session_id: str, payload: Dict[str, Any]) -> None:
        if not session_id:
            return
        ap = self._adversarial_path(session_id)
        try:
            ap.parent.mkdir(parents=True, exist_ok=True)
            with open(ap, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def load_adversarial_events(self, session_id: str) -> List[Dict[str, Any]]:
        if not session_id:
            return []
        ap = self._adversarial_path(session_id)
        if not ap.is_file():
            return []
        items: List[Dict[str, Any]] = []
        try:
            for ln in ap.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                row = json.loads(ln)
                if isinstance(row, dict):
                    items.append(row)
        except (OSError, ValueError):
            pass
        return items

    def active_adversarial_events(self) -> List[Dict[str, Any]]:
        rec = self.session_ref.get("record")
        return self.load_adversarial_events(rec.id) if rec is not None else []

    def _pending_call_key(self, run_state: Optional[AgentState] = None) -> str:
        st = run_state or self.state
        with self.loop._state_lock:
            messages = list(st.messages)
        for idx in range(len(messages) - 1, -1, -1):
            calls = messages[idx].tool_calls
            if not calls:
                continue
            answered = {m.tool_call_id for m in messages[idx + 1:]}
            call = next((tc for tc in calls if tc.id not in answered), None)
            return _diff_key(call) if call is not None else ""
        return ""

    def save_ui_event(
        self,
        session_id: str,
        tc_key: str,
        kind: str,
        message: str,
        *,
        ok: Optional[bool] = None,
    ) -> None:
        if not session_id or not tc_key:
            return
        ep = self._events_path(session_id)
        try:
            ep.parent.mkdir(parents=True, exist_ok=True)
            rec: Dict[str, Any] = {
                "key": tc_key,
                "kind": kind,
                "message": str(message or "")[:500],
            }
            if ok is not None:
                rec["ok"] = bool(ok)
            with open(ep, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def load_ui_events(self, session_id: str) -> Dict[str, Dict[str, Any]]:
        if not session_id:
            return {}
        ep = self._events_path(session_id)
        if not ep.is_file():
            return {}
        grouped: Dict[str, Dict[str, Any]] = {}
        try:
            for ln in ep.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                row = json.loads(ln)
                if not isinstance(row, dict) or not row.get("key"):
                    continue
                key = str(row["key"])
                kind = str(row.get("kind", ""))
                msg = str(row.get("message", ""))
                entry = grouped.setdefault(key, {"label": "", "result_label": "", "result_ok": None, "sub_logs": []})
                if kind == "tool_call" and msg:
                    entry["label"] = msg
                elif kind == "tool_result":
                    if msg:
                        entry["result_label"] = msg
                    if "ok" in row:
                        entry["result_ok"] = bool(row["ok"])
                elif kind in ("subagent", "cmd_line") and msg:
                    prefix = "↳ " if kind == "subagent" else ""
                    if len(entry["sub_logs"]) < 120:
                        entry["sub_logs"].append(prefix + msg)
        except (OSError, ValueError):
            pass
        return grouped

    def active_ui_events(self) -> Dict[str, Dict[str, Any]]:
        rec = self.session_ref.get("record")
        return self.load_ui_events(rec.id) if rec is not None else {}

    def load_image_previews(self, session_id: str) -> Dict[str, Any]:
        if not session_id:
            return {}
        merged: Dict[str, Any] = {}
        p = self._preview_path(session_id)
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged.update(raw)
            except (OSError, ValueError):
                pass
        dp = self._diffs_path(session_id)
        if dp.is_file():
            try:
                for ln in dp.read_text(encoding="utf-8").splitlines():
                    if not ln.strip():
                        continue
                    row = json.loads(ln)
                    if isinstance(row, dict) and row.get("key"):
                        merged[str(row["key"])] = str(row.get("diff", ""))
            except (OSError, ValueError):
                pass
        return merged

    def active_image_previews(self) -> Dict[str, Any]:
        rec = self.session_ref.get("record")
        return self.load_image_previews(rec.id) if rec is not None else {}

    def save_image_preview(self, session_id: str, msg_index: int, imgs: List[Dict[str, str]]) -> None:
        if not session_id or not imgs:
            return
        capped = [
            {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
            for im in imgs[:4]
            if isinstance(im, dict) and im.get("data") and len(str(im.get("data", ""))) <= _MAX_PREVIEW_DATA_CHARS
        ]
        if not capped:
            return
        p = self._preview_path(session_id)
        store: Dict[str, Any] = {}
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    store = raw
            except (OSError, ValueError):
                pass
        store[str(msg_index)] = capped
        try:
            _atomic_write_text(p, json.dumps(store, ensure_ascii=False))
        except OSError:
            pass

    def save_diff(self, diff_text: str) -> None:
        """Сохраняет diff выполняющегося сейчас вызова в append-only журнал без перезаписи base64-превью."""
        with self.loop._state_lock:
            messages = list(self.state.messages)
        for idx in range(len(messages) - 1, -1, -1):
            calls = messages[idx].tool_calls
            if not calls:
                continue
            answered = {m.tool_call_id for m in messages[idx + 1:]}
            call = next((tc for tc in calls if tc.id not in answered), None)
            if call is None:
                return
            rec = self.session_ref.get("record") or self.persist_session()
            dp = self._diffs_path(rec.id)
            try:
                dp.parent.mkdir(parents=True, exist_ok=True)
                line = json.dumps({"key": _diff_key(call), "diff": diff_text[:200_000]}, ensure_ascii=False)
                with open(dp, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass
            return

    def delete_image_previews(self, session_id: str) -> None:
        for p in (
            self._preview_path(session_id),
            self._diffs_path(session_id),
            self._events_path(session_id),
            self._adversarial_path(session_id),
        ):
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass

    def append_backlog_log(self, level: str, message: str) -> None:
        entry = {"level": level, "message": message}
        self._backlog_logs.append(entry)
        if len(self._backlog_logs) > 400:
            del self._backlog_logs[:-400]
        self.broadcast("backlog", {"running": self._backlog_running, "entry": entry})

    def cached_lsp_servers(self) -> Dict[str, List[str]]:
        now = time.monotonic()
        if self._lsp_cache is not None and (now - self._lsp_cache[0]) < 60.0:
            return self._lsp_cache[1]
        servers = self.lsp.available_servers()
        self._lsp_cache = (now, servers)
        return servers

    def subscribe(self) -> queue.Queue[Optional[Tuple[int, str, Dict[str, Any]]]]:
        q: queue.Queue[Optional[Tuple[int, str, Dict[str, Any]]]] = queue.Queue(maxsize=500)
        with self._clients_lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[Optional[Tuple[int, str, Dict[str, Any]]]]) -> None:
        with self._clients_lock:
            if q in self._clients:
                self._clients.remove(q)

    def replay_events_since(self, last_id: int) -> Tuple[List[Tuple[int, str, Dict[str, Any]]], bool]:
        """Возвращает (пропущенные_события, буфер_устарел)."""
        if last_id <= 0:
            return [], False
        with self._clients_lock:
            if not self._sse_buffer:
                return [], False
            oldest_seq = self._sse_buffer[0][0]
            stale = last_id < (oldest_seq - 1)
            missed = [item for item in self._sse_buffer if item[0] > last_id]
            return missed, stale

    def broadcast(self, event: str, data: Dict[str, Any]) -> None:
        with self._clients_lock:
            self._sse_seq += 1
            seq = self._sse_seq
            item = (seq, event, data)
            self._sse_buffer.append(item)
            clients = list(self._clients)
        critical = event in _CRITICAL_SSE_EVENTS
        for q in clients:
            try:
                q.put_nowait(item)
            except queue.Full:
                if not critical and event != "state":
                    continue
                try:
                    q.get_nowait()
                    q.put_nowait(item)
                except (queue.Empty, queue.Full):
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
        sid = self._current_event_sid()
        run_ctx = self._active_runs.get(sid) if sid else None
        if kind == "tool_output":
            if run_ctx is not None:
                run_ctx["last_tool_output"] = message
            else:
                self._last_tool_output = message
            return
        if kind == "tool_call":
            step_txt = message.strip().splitlines()[0][:72]
            if run_ctx is not None:
                run_ctx["live_step"] = step_txt
            self._live_step = step_txt
            tc_key = self._pending_call_key(run_ctx["state"] if run_ctx is not None else self.state)
            if sid and tc_key:
                self.save_ui_event(sid, tc_key, "tool_call", message)
            self.broadcast("tool_call", {"message": message, "live_step": step_txt, "session_id": sid})
        elif kind == "tool_result":
            step_txt = "Анализирую результат..."
            if run_ctx is not None:
                run_ctx["live_step"] = step_txt
                out_txt = str(run_ctx.pop("last_tool_output", "") or "")
            else:
                out_txt = self._last_tool_output
                self._last_tool_output = ""
            self._live_step = step_txt
            ok_res = ": FAIL" not in message and not message.endswith("FAIL")
            tc_key = self._pending_call_key(run_ctx["state"] if run_ctx is not None else self.state)
            if sid and tc_key:
                self.save_ui_event(sid, tc_key, "tool_result", message, ok=ok_res)
            self.broadcast("tool_result", {
                "message": message,
                "ok": ok_res,
                "output": out_txt,
                "live_step": step_txt,
                "session_id": sid,
            })
        elif kind == "diff":
            file_path = ""
            for ln in message.splitlines()[:5]:
                if ln.startswith("+++ "):
                    raw_p = ln[4:].strip()
                    file_path = raw_p[2:] if raw_p.startswith("b/") else raw_p
                    break
            if file_path and file_path != "/dev/null":
                if run_ctx is not None:
                    run_ctx["file_ops"][file_path] = "modified"
                else:
                    self._file_ops[file_path] = "modified"
            self.save_diff(message)
            self.broadcast("diff", {"diff": message, "path": file_path, "session_id": sid})
        elif kind == "subagent":
            step_txt = message.strip().splitlines()[0][:72]
            if run_ctx is not None:
                run_ctx["live_step"] = step_txt
            self._live_step = step_txt
            tc_key = self._pending_call_key(run_ctx["state"] if run_ctx is not None else self.state)
            if sid and tc_key:
                self.save_ui_event(sid, tc_key, "subagent", message)
            m_sub = re.match(r"^\[([^\]]+)\]\s*(.*)$", message.strip())
            if m_sub:
                role_lbl, sub_body = m_sub.group(1).strip(), m_sub.group(2).strip()
                sub_key = f"{sid}:{role_lbl}"
                with self._run_lock:
                    if sub_body.startswith("завершён"):
                        self._active_subagents.pop(sub_key, None)
                    elif sub_body.startswith("старт:"):
                        self._active_subagents[sub_key] = {
                            "role": role_lbl,
                            "task": sub_body[len("старт:"):].strip()[:120],
                            "step": "старт...",
                            "session_id": sid,
                            "started_at": time.time(),
                        }
                    else:
                        cur_sub = self._active_subagents.get(sub_key)
                        if cur_sub is not None:
                            cur_sub["step"] = sub_body[:80]
                        else:
                            self._active_subagents[sub_key] = {
                                "role": role_lbl,
                                "task": "",
                                "step": sub_body[:80],
                                "session_id": sid,
                                "started_at": time.time(),
                            }
                    active_subs = [
                        dict(v) for v in self._active_subagents.values()
                        if not sid or v.get("session_id") == sid
                    ]
            else:
                active_subs = []
            self.broadcast("subagent", {
                "message": message,
                "live_step": step_txt,
                "session_id": sid,
                "active_subagents": active_subs,
            })
        elif kind == "plan":
            items_src = run_ctx["state"].plan_items if run_ctx is not None else self.state.plan_items
            self.broadcast("plan", {"message": message, "items": list(items_src), "session_id": sid})
        elif kind == "taint":
            tainted = message.strip() not in ("0", "false", "off", "")
            self.broadcast("state", self.snapshot_status())
            if tainted:
                self.broadcast("taint", {"untrusted_external": True, "session_id": sid})
        elif kind in ("budget", "limit", "cancelled"):
            self.broadcast("error", {"message": message, "kind": kind, "session_id": sid})
        elif kind == "adversarial":
            try:
                adv_data = json.loads(message)
                if not isinstance(adv_data, dict):
                    adv_data = {"kind": "adversarial", "message": str(message)}
            except ValueError:
                adv_data = {"kind": "adversarial", "message": str(message)}
            adv_data.setdefault("kind", "adversarial")
            adv_data["session_id"] = sid
            if run_ctx is not None and "adv_run_id" in run_ctx:
                adv_data.setdefault("run_id", run_ctx["adv_run_id"])
            if sid:
                self.save_adversarial_event(sid, adv_data)
            self.broadcast("adversarial", adv_data)
        elif kind == "steering":
            self.broadcast("steering", {"message": message, "session_id": sid})
        elif kind == "cmd_line":
            tc_key = self._pending_call_key(run_ctx["state"] if run_ctx is not None else self.state)
            if sid and tc_key:
                self.save_ui_event(sid, tc_key, "cmd_line", message)
            self.broadcast("cmd_line", {"line": message, "session_id": sid})
        elif kind in ("thinking_start", "thinking_end", "thinking_stream_end", "stream_end"):
            step_txt = self._live_step
            if kind == "thinking_start":
                step_txt = "Размышляю..."
            elif kind in ("thinking_end", "thinking_stream_end"):
                step_txt = "Формулирую ответ..."
            if run_ctx is not None:
                run_ctx["live_step"] = step_txt
            self._live_step = step_txt
            self.broadcast(kind, {"message": message, "live_step": step_txt, "session_id": sid})
        else:
            self.broadcast("tool_result", {"message": f"[{kind}] {message}", "ok": True, "session_id": sid})

    def _request_confirm(
        self,
        kind: str,
        title: str,
        detail: str = "",
        *,
        session_id: Optional[str] = None,
        session_title: Optional[str] = None,
    ) -> str:
        evt = threading.Event()
        sid = self._current_event_sid() if session_id is None else session_id
        sess_title = session_title or ""
        if sid and not sess_title and sid != "__backlog__":
            rec_s = self.session_mgr.load(sid)
            if rec_s is not None:
                sess_title = rec_s.title
        with self._confirm_lock:
            self._confirm_seq += 1
            cid = f"c_{self._confirm_seq}"
            rec: Dict[str, Any] = {
                "id": cid,
                "kind": kind,
                "title": title,
                "detail": detail,
                "session_id": sid,
                "session_title": sess_title,
                "event": evt,
                "choice": "deny",
            }
            self._pending_confirm = rec
        self.broadcast("confirm_request", {
            "id": cid,
            "kind": kind,
            "title": title,
            "detail": detail,
            "session_id": sid,
            "session_title": sess_title,
            "tainted": bool(self.state.untrusted_external),
        })
        deadline = time.monotonic() + 300
        while not evt.is_set() and not self._cancel_event.is_set() and time.monotonic() < deadline:
            evt.wait(timeout=0.2)
        with self._confirm_lock:
            choice = str(rec.get("choice", "deny"))
            if self._pending_confirm is rec:
                self._pending_confirm = None
        return choice

    def _confirm_command(self, cmd: str) -> bool:
        return self._request_confirm("command", cmd) in ("allow", "allow_all")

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
        with self.loop._state_lock:
            ctx_tokens = sum(estimate_tokens(m.content) + 4 for m in st.messages)
            touched: Dict[str, str] = dict(self._file_ops)
            for p in list(st.modified_files):
                touched.setdefault(p, "modified")
            for p, _, _ in list(st.read_cache.keys()):
                touched.setdefault(p, "read")
            cost_map = {
                k: round(float(v), 6)
                for k, v in sorted(list(st.cost_by_model.items()), key=lambda kv: -kv[1])
            }
            plan_copy = list(st.plan_items)
            total_cost = round(st.total_cost_usd, 6)
            total_steps = st.total_steps
            total_in = st.total_input_tokens
            total_out = st.total_output_tokens
            total_cached = st.total_cached_tokens
            total_think = st.total_thinking_tokens
            last_model = st.last_model or ""
            undo_avail = bool(st.undo_stack)
            plan_mode_st = st.plan_mode
            untrusted = bool(st.untrusted_external)
            prompt_mode_st = st.prompt_mode
            st_active_model = st.active_model
            st_sel_mode = st.selection_mode
            st_think = st.thinking_level
            st_confirm = st.confirm_edits
        budget_tok = self.loop._effective_context_budget()
        eff_sel = st_sel_mode or self.router.selection_mode
        eff_active = (st_active_model if st_sel_mode else (st_active_model or self.router.active_model)) or ""
        eff_think = st_think or self.router.thinking_level
        eff_confirm = bool(self.loop.confirm_edits if st_confirm is None else st_confirm)
        eff_model_cfg = self.router._find_model(eff_active) if eff_active else None
        eff_active_label = (
            eff_model_cfg.model
            if eff_model_cfg is not None
            else (self.router.active_model_label() if eff_active else "")
        )
        next_info = self.router.next_model_info(
            model_override=eff_active or None,
            selection_mode_override=eff_sel,
        )
        next_label = str(next_info.get("model") or next_info.get("name") or "")
        rec = self.session_ref.get("record")
        cur_sid = rec.id if rec is not None else ""
        with self._run_lock:
            active_ids = sorted(self._active_runs.keys())
            cur_run = self._active_runs.get(cur_sid)
            if cur_run is not None:
                cur_busy = True
                cur_live = str(cur_run.get("live_step", "") or "")
            elif self._active_runs:
                cur_busy = False
                cur_live = ""
            else:
                cur_busy = bool(self._busy)
                cur_live = self._live_step if self._busy else ""
        return {
            "busy": cur_busy,
            "any_busy": bool(active_ids or self._busy),
            "active_session_ids": active_ids,
            "backlog_running": self._backlog_running,
            "access_level": self.loop.access_level,
            "access_label": access_level_label(self.loop.access_level),
            "plan_mode": bool(self.loop.plan_mode or plan_mode_st),
            "confirm_edits": eff_confirm,
            "adversarial_mode": bool(
                self.state.adversarial_mode
                if self.state.adversarial_mode is not None
                else self.cfg.project.adversarial_mode
            ),
            "untrusted_external": untrusted,
            "thinking_level": eff_think,
            "selection_mode": eff_sel,
            "active_model": eff_active,
            "active_model_label": eff_active_label,
            "next_model_label": next_label,
            "allow_fallback": bool(self.router.allow_fallback),
            "active_prompt": prompt_mode_st or self.cfg.prompts.active_prompt,
            "session_id": rec.id if rec is not None else "",
            "session_title": rec.title if rec is not None else "Новая сессия",
            "project_name": self.root.name,
            "workspace_path": str(self.root),
            "context_tokens": ctx_tokens,
            "context_budget": budget_tok,
            "total_cost_usd": total_cost,
            "cost_by_model": cost_map,
            "max_cost_usd": self.cfg.budget.max_cost_usd,
            "total_steps": total_steps,
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_cached_tokens": total_cached,
            "total_thinking_tokens": total_think,
            "last_model": last_model,
            "undo_available": undo_avail,
            "can_resume": bool(self._last_turn_interrupted and not cur_busy),
            "live_step": cur_live,
            "plan_items": plan_copy,
            "active_subagents": [
                dict(v) for v in self._active_subagents.values()
                if not cur_sid or v.get("session_id") == cur_sid
            ],
            "pending_confirm": (
                {
                    "id": self._pending_confirm["id"],
                    "kind": self._pending_confirm["kind"],
                    "title": self._pending_confirm["title"],
                    "detail": self._pending_confirm["detail"],
                    "session_id": self._pending_confirm.get("session_id", ""),
                    "session_title": self._pending_confirm.get("session_title", ""),
                    "tainted": bool(self.state.untrusted_external),
                }
                if self._pending_confirm is not None
                else None
            ),
            "files": [{"path": k, "op": v} for k, v in sorted(touched.items())],
            "tasks": self.loop.bg_tasks.list_tasks(),
        }

    def _record_recent_workspace(self, ws_path: Path) -> None:
        rec_file = user_config_dir() / "workspaces.json"
        resolved = str(ws_path.resolve())
        items: List[str] = []
        if rec_file.is_file():
            try:
                raw = json.loads(rec_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw, list):
                    items = [str(x) for x in raw if str(x).strip()]
            except (OSError, ValueError):
                pass
        items = [resolved] + [x for x in items if x != resolved]
        try:
            _atomic_write_text(rec_file, json.dumps(items[:20], indent=2, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def recent_workspaces(self) -> List[str]:
        seen: List[str] = [str(self.root)]
        rec_file = user_config_dir() / "workspaces.json"
        if rec_file.is_file():
            try:
                raw = json.loads(rec_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw, list):
                    for x in raw:
                        sx = str(x).strip()
                        if sx and sx not in seen and Path(sx).is_dir():
                            seen.append(sx)
            except (OSError, ValueError):
                pass
        for s in self.session_mgr.list_sessions()[:40]:
            if s.workspace_path and s.workspace_path not in seen and Path(s.workspace_path).is_dir():
                seen.append(s.workspace_path)
        return seen[:20]

    def switch_workspace(self, target_path: Path) -> Tuple[bool, str]:
        try:
            new_root = target_path.expanduser().resolve()
        except OSError as exc:
            return False, f"Некорректный путь: {exc}"
        if not new_root.is_dir():
            return False, f"Папка не найдена: {new_root}"
        with self._run_lock:
            if self._active_runs or self._busy or self._backlog_running:
                return False, "Дождитесь завершения активной задачи перед сменой воркспейса."
        if new_root == self.root:
            self._record_recent_workspace(new_root)
            return True, f"Воркспейс уже активен: {new_root}"

        old_access = self.loop.access_level
        old_confirm = self.loop.confirm_edits
        old_plan = self.loop.plan_mode
        old_auto = self.loop.auto_confirm
        self.lsp.close_all()
        self.loop.bg_tasks.stop_all()
        self.loop.mcp.close_all()

        new_cfg = load_config(new_root)
        new_cfg.selection_mode = self.router.selection_mode
        new_cfg.active_model = self.router.active_model
        new_cfg.thinking_level = self.router.thinking_level
        new_cfg.project.access_level = old_access

        new_lsp = LSPManager(new_root)
        new_loop = AgentLoop(
            new_root,
            new_cfg,
            router=self.router,
            lsp=new_lsp,
            auto_confirm=old_auto,
            confirm_edits=old_confirm,
            plan_mode=old_plan,
            access_level=old_access,
            close_lsp_on_finish=False,
        )
        self.root = new_root
        self.cfg = new_cfg
        self.lsp = new_lsp
        self.loop = new_loop
        self.session_mgr = SessionManager(new_root, base_dir=self.session_mgr.root_dir)
        self._console_cwd = new_root
        self.terminal.change_dir(new_root)
        self._lsp_cache = None
        self._file_ops.clear()
        self._install_loop_hooks()
        self.loop.refresh_system_prompt(self.state)
        self._record_recent_workspace(new_root)
        self.broadcast("state", self.snapshot_status())
        return True, f"Воркспейс переключён: {new_root}"

    def persist_session(self) -> SessionRecord:

# --- workspace helpers ---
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
        rec_cur = self.session_ref.get("record") or self.persist_session()
        run_sid = rec_cur.id
        run_state = self.state
        cancel_ev = threading.Event()
        with self._run_lock:
            if self._backlog_running or run_sid in self._active_runs:
                return False, "В этой сессии агент уже выполняет задачу."
            run_ctx: Dict[str, Any] = {
                "session_id": run_sid,
                "state": run_state,
                "cancel_event": cancel_ev,
                "live_step": "Отправка запроса...",
                "file_ops": {},
                "last_tool_output": "",
            }
            self._active_runs[run_sid] = run_ctx
            self._busy = True
            self._live_step = "Отправка запроса..."
            self._cancel_event = cancel_ev

        def _save_run_session() -> SessionRecord:
            rec_save = self.session_mgr.load(run_sid) or rec_cur
            state_to_session(rec_save, run_state, self.router, self.cfg)
            self.session_mgr.save(rec_save)
            cur_ref = self.session_ref.get("record")
            if cur_ref is not None and cur_ref.id == run_sid:
                cur_ref.title = rec_save.title
            return rec_save

        def _worker() -> None:
            self._tls.session_id = run_sid
            try:
                self.broadcast("state", self.snapshot_status())
                if images:
                    clean_imgs = [
                        {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
                        for im in images[:4]
                        if isinstance(im, dict) and im.get("data")
                    ]
                    if clean_imgs:
                        with self.loop._state_lock:
                            img_idx = len(run_state.messages)
                            run_state.messages.append(
                                LLMMessage(role="user", content="[Прикреплённое изображение]", images=clean_imgs)
                            )
                        self.save_image_preview(run_sid, img_idx, clean_imgs)
                answer, _ = self.loop.run(
                    message,
                    state=run_state,
                    cancel_event=cancel_ev,
                )
                eff_adv = (
                    run_state.adversarial_mode
                    if run_state.adversarial_mode is not None
                    else self.cfg.project.adversarial_mode
                )
                if eff_adv and not cancel_ev.is_set():
                    target_files = list(run_state.modified_files)
                    if not target_files and GitDetector.is_git_repo(self.root):
                        target_files = list(GitDetector.get_changed_files(self.root) or [])
                    if target_files:
                        run_ctx["adv_run_id"] = f"adv_{int(time.time() * 1000)}"
                        adv_res = run_adversarial_duel(
                            self.loop,
                            message,
                            run_state,
                            target_files,
                            max_rounds=self.cfg.project.adversarial_max_rounds,
                        )
                        if adv_res.summary:
                            answer = f"{answer}\n\n---\n{adv_res.summary}".strip()
                self._last_turn_interrupted = False
                rec_done = _save_run_session()
                self.broadcast("done", {
                    "answer": answer,
                    "session_id": rec_done.id,
                    "session_title": rec_done.title,
                    "status": self.snapshot_status(),
                    "messages": _serialize_messages_for_ui(
                        run_state,
                        self.load_image_previews(rec_done.id),
                        ui_events=self.load_ui_events(rec_done.id),
                    ),
                    "adversarial_events": self.load_adversarial_events(rec_done.id),
                })
            except TaskCancelled:
                rec_c = _save_run_session() if len(run_state.messages) > 1 else None
                self.broadcast("done", {
                    "answer": "Задача остановлена пользователем.",
                    "cancelled": True,
                    "session_id": run_sid,
                    "status": self.snapshot_status(),
                    "messages": _serialize_messages_for_ui(
                        run_state, self.load_image_previews(rec_c.id) if rec_c else {}
                    ),
                })
            except RouterError as exc:
                self.broadcast("error", {"message": str(exc), "session_id": run_sid})
            except Exception as exc:
                self.broadcast("error", {"message": f"Внутренняя ошибка: {exc}", "session_id": run_sid})
            finally:
                with self._run_lock:
                    self._active_runs.pop(run_sid, None)
                    self._busy = bool(self._active_runs)
                    if not self._active_runs:
                        self._live_step = ""
                self.broadcast("state", self.snapshot_status())

        threading.Thread(target=_worker, daemon=True, name=f"vazir-web-agent-{run_sid[-6:]}").start()
        return True, "started"

    def steer_chat(self, message: str, session_id: Optional[str] = None) -> Tuple[bool, str]:
        """Отправляет корректирующую инструкцию активному ходу (mid-turn steering)."""
        clean = message.strip()
        if not clean:
            return False, "Пустое сообщение."
        target_sid = session_id or (self.session_ref["record"].id if self.session_ref.get("record") else "")
        with self._run_lock:
            ctx = self._active_runs.get(target_sid)
        if ctx is None:
            return False, "В этой сессии сейчас нет активной задачи."
        self.loop.steer(ctx["state"], clean)
        return True, "Корректировка передана агенту."

    def resume_chat(self) -> Tuple[bool, str]:
        """Продолжает прерванный ход с последнего консистентного состояния истории."""
        if not any(m.role == "user" for m in self.state.messages):
            return False, "Нет задачи для продолжения."
        with self.loop._state_lock:
            self.loop._sanitize_tool_pairs(self.state.messages)
            if self.state.messages and self.state.messages[-1].role == "assistant" and self.state.messages[-1].tool_calls:
                for tc in self.state.messages[-1].tool_calls:
                    self.state.messages.append(
                        LLMMessage(role="tool", tool_call_id=tc.id, name=tc.name, content="[interrupted]")
                    )
        self._last_turn_interrupted = False
        return self.start_chat(
            "[RESUME] Продолжи выполнение текущей задачи ровно с места остановки. Не повторяй уже успешно выполненные шаги."
        )

    def cancel_chat(self, session_id: Optional[str] = None) -> None:
        target_sid = session_id or (self.session_ref["record"].id if self.session_ref.get("record") else "")
        with self._run_lock:
            ctx = self._active_runs.get(target_sid)
            if ctx is not None:
                ctx["cancel_event"].set()
            else:
                self._cancel_event.set()
        with self._confirm_lock:
            if self._pending_confirm is not None:
                self._pending_confirm["choice"] = "deny"
                self._pending_confirm["event"].set()


class _VazirThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer, подавляющий шумные трейсбеки при обрыве соединения клиентом."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _CLIENT_DISCONNECT_ERRORS):
            return
        super().handle_error(request, client_address)


def _bind_server_with_fallback(
    host: str,
    port: int,
    handler_cls: type[Any],
    *,
    max_attempts: int = 20,
) -> Tuple[ThreadingHTTPServer, int]:
    if port == 0:
        srv = _VazirThreadingHTTPServer((host, 0), handler_cls)
        return srv, int(srv.server_address[1])
    last_exc: Optional[OSError] = None
    for candidate in range(port, min(65536, port + max_attempts)):
        try:
            srv = _VazirThreadingHTTPServer((host, candidate), handler_cls)
            return srv, candidate
        except OSError as exc:
            last_exc = exc
            if exc.errno in (errno.EADDRINUSE, 10048) or "address already in use" in str(exc).lower():
                continue
            raise
    assert last_exc is not None
    raise last_exc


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
    """Создаёт настроенный ThreadingHTTPServer (с автоподбором порта при занятости), WebAppState и URL."""
    app = WebAppState(root, cfg, router, lsp, loop, state, token=token, session_ref=session_ref)
    server, actual_port = _bind_server_with_fallback(host, port, _make_handler(app))
    server.daemon_threads = True
    actual_host = server.server_address[0]
    if port != 0 and actual_port != port:
        print(f"Порт {port} занят — Web UI запущен на порту {actual_port}.", flush=True)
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
        root, cfg, router, lsp, loop, state, host=host, port=port, token=token, session_ref=session_ref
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
        app.terminal.stop()
        app.close_streams()
        app.restore_loop_hooks()
        server.server_close()
        lsp.close_all()
        loop.bg_tasks.stop_all()
        loop.mcp.close_all()
    return 0
