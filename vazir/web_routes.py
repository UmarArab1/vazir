"""HTTP/SSE диспетчер локального Web UI vazir (делегирует логику в web_handlers/*)."""

from __future__ import annotations

import json
import mimetypes
import queue
import secrets
import urllib.parse
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from vazir.context.mapper import GitDetector, collect_files
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside
from vazir.core.sessions import extract_user_prompt_text
from vazir.tools.fs import read_file
from vazir.web_handlers import bench as bench_h
from vazir.web_handlers import git as git_h
from vazir.web_handlers import sessions as sess_h
from vazir.web_handlers import settings as set_h
from vazir.web_handlers import tasks as task_h
from vazir.web_handlers import tickets as tkt_h

if TYPE_CHECKING:
    from vazir.web import WebAppState

_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_COOKIE_NAME = "vazir_token"
_MAX_BODY_BYTES = 15 * 1024 * 1024
_CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)

_MIME_OVERRIDES = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json; charset=utf-8",
}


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


def make_handler(app: "WebAppState") -> type[BaseHTTPRequestHandler]:
    from vazir.web import _render_html_with_includes, _serialize_messages_for_ui

    class _VazirWebHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def handle_one_request(self) -> None:
            try:
                super().handle_one_request()
            except _CLIENT_DISCONNECT_ERRORS:
                self.close_connection = True

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            try:
                self.end_headers()
                self.wfile.write(body)
            except _CLIENT_DISCONNECT_ERRORS:
                self.close_connection = True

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
            try:
                self.end_headers()
                self.wfile.write(body)
            except _CLIENT_DISCONNECT_ERRORS:
                self.close_connection = True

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
            ctype = _MIME_OVERRIDES.get(target.suffix) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            cookie_val = None
            if target.suffix == ".html" and (query.get("token") or [""])[0]:
                cookie_val = f"{_COOKIE_NAME}={app.token}; HttpOnly; SameSite=Strict; Path=/"
            payload = (
                _render_html_with_includes(app.static_dir.resolve(), target)
                if target.suffix == ".html"
                else target.read_bytes()
            )
            self._send_bytes(HTTPStatus.OK, payload, ctype, set_cookie=cookie_val)

        def _handle_sse(self, query: Optional[Dict[str, List[str]]] = None) -> None:
            raw_last_id = (self.headers.get("Last-Event-ID") or "").strip()
            if not raw_last_id and query:
                raw_last_id = ((query.get("last_event_id") or [""])[0]).strip()
            try:
                last_id = int(raw_last_id) if raw_last_id else 0
            except ValueError:
                last_id = 0

            q = app.subscribe()
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                missed, stale = app.replay_events_since(last_id)
                if last_id > 0 and not stale and missed:
                    for seq, evt_name, data in missed:
                        payload = json.dumps(data, ensure_ascii=False)
                        self.wfile.write(f"id: {seq}\nevent: {evt_name}\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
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
                    seq, evt_name, data = item
                    if last_id > 0 and seq <= last_id:
                        continue
                    payload = json.dumps(data, ensure_ascii=False)
                    self.wfile.write(f"id: {seq}\nevent: {evt_name}\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
                return
            finally:
                app.unsubscribe(q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            if not self._authorize(query):
                return

            if path.startswith("/api/bench/"):
                code, payload = bench_h.handle_get(app, path)
                self._send_json(code, payload)
                return
            if path == "/api/stream":
                self._handle_sse(query)
                return
            if path == "/api/state":
                self._send_json(HTTPStatus.OK, {"ok": True, **app.snapshot_status()})
                return
            if path == "/api/messages":
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "messages": _serialize_messages_for_ui(
                        app.state,
                        app.active_image_previews(),
                        ui_events=app.active_ui_events(),
                    ),
                    "adversarial_events": app.active_adversarial_events(),
                    "status": app.snapshot_status(),
                })
                return
            if path == "/api/sessions":
                code, payload = sess_h.list_sessions(app)
                self._send_json(code, payload)
                return
            if path == "/api/sessions/search":
                q_s = (query.get("q") or [""])[0]
                ws_s = (query.get("workspace") or [""])[0]
                code, payload = sess_h.search_sessions_api(app, q_s, ws_s)
                self._send_json(code, payload)
                return
            if path.startswith("/api/sessions/"):
                rest = path.split("/api/sessions/", 1)[1].strip("/")
                if rest.endswith("/export"):
                    sid = rest[: -len("/export")].strip("/")
                    fmt = (query.get("format") or ["md"])[0]
                    code, payload = sess_h.export_session(app, sid, fmt)
                    self._send_json(code, payload)
                    return
                switch_ws = (query.get("switch_workspace") or ["1"])[0] not in ("0", "false")
                code, payload = sess_h.load_session(app, rest, switch_ws=switch_ws)
                self._send_json(code, payload)
                return
            if path == "/api/workspace/browse":
                raw_p = (query.get("path") or [""])[0]
                code, payload = sess_h.browse_workspace(app, raw_p)
                self._send_json(code, payload)
                return
            if path == "/api/setup":
                self._send_json(HTTPStatus.OK, set_h.get_setup_status(app))
                return
            if path == "/api/models":
                self._send_json(HTTPStatus.OK, set_h.list_models(app))
                return
            if path == "/api/settings":
                self._send_json(HTTPStatus.OK, set_h.get_settings_short(app))
                return
            if path == "/api/settings/full":
                self._send_json(HTTPStatus.OK, set_h.get_settings_full(app))
                return
            if path == "/api/notes":
                self._send_json(HTTPStatus.OK, set_h.get_notes(app))
                return
            if path == "/api/tickets":
                self._send_json(HTTPStatus.OK, tkt_h.list_tickets_payload(app))
                return
            if path == "/api/tickets/branches":
                self._send_json(HTTPStatus.OK, tkt_h.list_backlog_branches(app))
                return
            if path == "/api/tickets/branches/diff":
                branch = (query.get("branch") or [""])[0]
                code, payload = tkt_h.get_branch_diff(app, branch)
                self._send_json(code, payload)
                return
            if path == "/api/git/status":
                code, payload = git_h.get_git_status(app)
                self._send_json(code, payload)
                return
            if path == "/api/checkpoints":
                cps = SafetyManager.list_checkpoints(app.root)
                self._send_json(HTTPStatus.OK, {"ok": True, "checkpoints": list(reversed(cps))})
                return
            if path == "/api/console/status":
                self._send_json(HTTPStatus.OK, task_h.console_status(app))
                return
            if path == "/api/tasks":
                self._send_json(HTTPStatus.OK, task_h.list_tasks(app))
                return
            if path.startswith("/api/tasks/") and path.endswith("/logs"):
                tid = path[len("/api/tasks/") : -len("/logs")].strip("/")
                try:
                    tail = int((query.get("tail") or ["120"])[0])
                except ValueError:
                    tail = 120
                code, payload = task_h.get_task_logs(app, tid, tail=tail)
                self._send_json(code, payload)
                return
            if path == "/api/diff":
                file_q = (query.get("path") or [""])[0]
                staged_q = (query.get("staged") or ["0"])[0] in ("1", "true", "yes")
                ok, out = GitDetector.get_diff(app.root, path=file_q, staged=staged_q)
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "diff": out})
                return
            if path == "/api/file":
                rel = (query.get("path") or [""])[0]
                if not rel:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing path"})
                    return
                ok, content = read_file(app.root, rel, max_lines=1000)
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok, "path": rel, "content": content})
                return
            if path == "/api/files":
                q_pref = ((query.get("q") or [""])[0]).lower()
                entries, _ = collect_files(app.root, all_files=True, max_files=1500)
                files = [e.rel for e in entries if not q_pref or q_pref in e.rel.lower()][:1000]
                self._send_json(HTTPStatus.OK, {"ok": True, "files": files, "total": len(entries)})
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

            if path.startswith("/api/bench/"):
                code, payload = bench_h.handle_post(app, path, data)
                self._send_json(code, payload)
                return
            if path == "/api/chat":
                msg = str(data.get("message", "") or "").strip()
                imgs = data.get("images") if isinstance(data.get("images"), list) else None
                if not msg and not imgs:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Empty message"})
                    return
                ok, status_msg = app.start_chat(msg or "Проанализируй прикреплённое изображение.", images=imgs)
                self._send_json(HTTPStatus.ACCEPTED if ok else HTTPStatus.CONFLICT, {"ok": ok, "status": status_msg})
                return
            if path == "/api/steer":
                msg = str(data.get("message", "") or "").strip()
                sid = str(data.get("session_id", "") or "").strip() or None
                ok, status_msg = app.steer_chat(msg, session_id=sid)
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": status_msg})
                return
            if path == "/api/resume":
                ok_res, status_res = app.resume_chat()
                self._send_json(HTTPStatus.ACCEPTED if ok_res else HTTPStatus.BAD_REQUEST, {"ok": ok_res, "status": status_res})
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
                code, payload = sess_h.new_session(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/sessions/fork":
                code, payload = sess_h.fork_session(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/workspace/switch":
                code, payload = sess_h.switch_workspace_api(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/models/select":
                code, payload = set_h.select_model(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/setup":
                code, payload = set_h.post_setup_save(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/keys/test":
                code, payload = set_h.test_provider_key_api(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/keys/clear":
                code, payload = set_h.clear_all_keys_api(app)
                self._send_json(code, payload)
                return
            if path == "/api/auth/github/device/start":
                code, payload = set_h.start_github_device_flow_api(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/auth/github/device/poll":
                code, payload = set_h.poll_github_device_flow_api(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/settings/attribution":
                code, payload = set_h.post_attribution_settings(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/models/discover":
                self._send_json(HTTPStatus.OK, set_h.discover_ollama(app, data))
                return
            if path == "/api/models/refresh":
                self._send_json(HTTPStatus.OK, set_h.refresh_models(app, data))
                return
            if path == "/api/doctor/ping":
                self._send_json(HTTPStatus.OK, set_h.run_doctor_ping(app))
                return
            if path == "/api/settings":
                code, payload = set_h.post_settings_short(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/settings/full":
                code, payload = set_h.post_settings_full(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/notes":
                code, payload = set_h.post_notes(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/mcp/reload":
                self._send_json(HTTPStatus.OK, set_h.mcp_reload(app))
                return
            if path == "/api/mcp/import":
                self._send_json(HTTPStatus.OK, set_h.mcp_import(app))
                return
            if path == "/api/extensions/install":
                code, payload = set_h.ext_install(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/extensions/remove":
                code, payload = set_h.ext_remove(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/tickets":
                code, payload = tkt_h.create_ticket(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/tickets/run":
                code, payload = tkt_h.run_tickets_backlog(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/tickets/import-github":
                code, payload = tkt_h.import_github_to_tickets(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/tickets/branches/pr":
                code, payload = tkt_h.create_branch_pr(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/tickets/branches/merge":
                code, payload = tkt_h.merge_branch(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/tickets/branches/delete":
                code, payload = tkt_h.delete_branch(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/git/commit":
                code, payload = git_h.handle_git_action(app, data)
                self._send_json(code, payload)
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
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg, "status": app.snapshot_status()})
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
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {
                    "ok": ok,
                    "message": msg,
                    "status": app.snapshot_status(),
                    "messages": _serialize_messages_for_ui(app.state, app.active_image_previews()),
                })
                return
            if path == "/api/checkpoints/restore":
                if app._busy:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."})
                    return
                cp_id = str(data.get("checkpoint_id", "") or "").strip() or None
                rel_path = str(data.get("path", "") or "").strip()
                if rel_path:
                    if resolve_inside(app.root, rel_path) is None:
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
                self._send_json(HTTPStatus.ACCEPTED if ok_r else HTTPStatus.CONFLICT, {
                    "ok": ok_r,
                    "prompt": last_prompt,
                    "status": status_r,
                    "messages": _serialize_messages_for_ui(app.state, app.active_image_previews()),
                })
                return
            if path == "/api/console/start":
                code, payload = task_h.console_start(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/console/restart":
                code, payload = task_h.console_restart(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/console/input":
                code, payload = task_h.console_input(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/console/resize":
                code, payload = task_h.console_resize(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/console/interrupt":
                code, payload = task_h.console_interrupt(app)
                self._send_json(code, payload)
                return
            if path == "/api/console/clear":
                code, payload = task_h.console_clear(app)
                self._send_json(code, payload)
                return
            if path == "/api/console/run":
                code, payload = task_h.run_console_command(app, data)
                self._send_json(code, payload)
                return
            if path == "/api/console/stop":
                code, payload = task_h.stop_console_command(app)
                self._send_json(code, payload)
                return
            if path.startswith("/api/tasks/") and path.endswith("/stop"):
                tid = path[len("/api/tasks/") : -len("/stop")].strip("/")
                code, payload = task_h.stop_task(app, tid)
                self._send_json(code, payload)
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
                code, payload = sess_h.rename_session(app, sid, data)
                self._send_json(code, payload)
                return
            if path.startswith("/api/tickets/"):
                name = urllib.parse.unquote(path.split("/api/tickets/", 1)[1].strip("/"))
                code, payload = tkt_h.update_ticket(app, name, data)
                self._send_json(code, payload)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"})

        def do_PUT(self) -> None:  # noqa: N802
            self.do_PATCH()

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            if not self._authorize(query):
                return
            if path.startswith("/api/sessions/"):
                sid = path.split("/api/sessions/", 1)[1].strip("/")
                code, payload = sess_h.delete_session(app, sid)
                self._send_json(code, payload)
                return
            if path.startswith("/api/tickets/"):
                name = urllib.parse.unquote(path.split("/api/tickets/", 1)[1].strip("/"))
                code, payload = tkt_h.delete_ticket(app, name)
                self._send_json(code, payload)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown API endpoint"})

    return _VazirWebHandler
