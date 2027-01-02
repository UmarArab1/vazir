"""Обработчики сессий и сообщений для Web UI."""

from __future__ import annotations

import json
import os
import string
import time
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from vazir.agent.loop import AgentState
from vazir.agent.router import LLMMessage
from vazir.core.config import PROMPT_MODES, THINKING_LEVELS, _atomic_write_text
from vazir.core.sessions import (
    SessionRecord,
    session_to_html,
    session_to_markdown,
    session_to_state,
    state_to_session,
)

if TYPE_CHECKING:
    from vazir.web import WebAppState


def list_sessions(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    from vazir.web import _serialize_session_summary

    items = [_serialize_session_summary(r) for r in app.session_mgr.list_sessions()]
    cur = app.session_ref.get("record")
    with app._run_lock:
        active_ids = sorted(app._active_runs.keys())
    return HTTPStatus.OK, {
        "ok": True,
        "active_id": cur.id if cur is not None else "",
        "active_session_ids": active_ids,
        "sessions": items,
    }


def export_session(app: "WebAppState", sid: str, fmt: str) -> Tuple[int, Dict[str, Any]]:
    fmt_low = fmt.strip().lower()
    if fmt_low not in ("md", "json", "html"):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "format должен быть md, json или html"}
    cur_rec = app.session_ref.get("record")
    if sid == "current":
        rec = SessionRecord(
            id=cur_rec.id if cur_rec is not None else time.strftime("%Y%m%d_%H%M%S"),
            title=cur_rec.title if cur_rec is not None else "Текущая сессия",
            created_at=cur_rec.created_at if cur_rec is not None else "",
            updated_at=cur_rec.updated_at if cur_rec is not None else "",
            workspace_path=str(app.root),
            workspace_name=app.root.name,
        )
        state_to_session(rec, app.state, app.router, app.cfg)
        ev_sid = cur_rec.id if cur_rec is not None else ""
    else:
        rec = app.session_mgr.load(sid)
        if rec is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Session not found"}
        ev_sid = rec.id
    if fmt_low == "json":
        content = json.dumps({
            "id": rec.id,
            "title": rec.title,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
            "workspace_path": rec.workspace_path,
            "active_model": rec.active_model,
            "selection_mode": rec.selection_mode,
            "total_steps": rec.total_steps,
            "total_input_tokens": rec.total_input_tokens,
            "total_output_tokens": rec.total_output_tokens,
            "total_cached_tokens": rec.total_cached_tokens,
            "total_thinking_tokens": rec.total_thinking_tokens,
            "total_cost_usd": rec.total_cost_usd,
            "cost_by_model": rec.cost_by_model,
            "modified_files": rec.modified_files,
            "messages": rec.messages,
        }, indent=2, ensure_ascii=False)
    elif fmt_low == "html":
        content = session_to_html(
            rec,
            ui_events=app.load_ui_events(ev_sid) if ev_sid else {},
            diffs=app.load_image_previews(ev_sid) if ev_sid else {},
        )
    else:
        content = session_to_markdown(rec)
    return HTTPStatus.OK, {
        "ok": True,
        "format": fmt_low,
        "filename": f"vazir_session_{rec.id}.{fmt_low}",
        "content": content,
    }


def load_session(app: "WebAppState", sid: str, *, switch_ws: bool = True) -> Tuple[int, Dict[str, Any]]:
    from vazir.web import _serialize_messages_for_ui, _serialize_session_summary

    rec = app.session_mgr.load(sid)
    if rec is None:
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Session not found"}
    with app._run_lock:
        other_running = bool(app._active_runs)
        running_ctx = app._active_runs.get(sid)
    if switch_ws and not other_running and not app._busy and rec.workspace_path:
        ws_target = Path(rec.workspace_path)
        if ws_target.is_dir() and ws_target.resolve() != app.root:
            app.switch_workspace(ws_target)
    if running_ctx is not None:
        loaded = running_ctx["state"]
    else:
        loaded = session_to_state(rec, app.loop._build_system_prompt())
        loaded.active_model = rec.active_model
        loaded.selection_mode = rec.selection_mode or ""
    if not other_running:
        if rec.active_model:
            app.router.select_model(rec.active_model)
        elif rec.selection_mode:
            app.router.set_selection_mode(rec.selection_mode)
        app.cfg.selection_mode = app.router.selection_mode
        app.cfg.active_model = app.router.active_model
        if rec.prompt_mode in PROMPT_MODES:
            app.cfg.prompts.active_prompt = rec.prompt_mode
        app.loop.plan_mode = loaded.plan_mode
        if loaded.thinking_level in THINKING_LEVELS:
            app.router.set_thinking_level(loaded.thinking_level)
            app.cfg.thinking_level = loaded.thinking_level
    app.state = loaded
    app.session_ref["record"] = rec
    app._file_ops.clear()
    app.loop.refresh_system_prompt(app.state)
    app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK, {
        "ok": True,
        "session": _serialize_session_summary(rec),
        "messages": _serialize_messages_for_ui(
            app.state,
            app.load_image_previews(rec.id),
            ui_events=app.load_ui_events(rec.id),
        ),
        "adversarial_events": app.load_adversarial_events(rec.id),
        "status": app.snapshot_status(),
    }


def new_session(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    from vazir.web import _serialize_session_summary

    with app._run_lock:
        has_legacy_busy = app._busy and not app._active_runs
    if has_legacy_busy:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."}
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
    return HTTPStatus.OK, {
        "ok": True,
        "session": _serialize_session_summary(rec),
        "messages": [],
        "status": app.snapshot_status(),
    }


def fork_session(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    from vazir.web import _serialize_messages_for_ui, _serialize_session_summary

    if app._busy:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."}
    raw_idx = data.get("message_index")
    src_sid = str(data.get("session_id", "") or "").strip()
    src_messages = app.state.messages
    if src_sid:
        src_rec = app.session_mgr.load(src_sid)
        if src_rec is None:
            return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Source session not found"}
        src_messages = session_to_state(src_rec, app.loop._build_system_prompt()).messages
    try:
        cut_idx = int(raw_idx) if raw_idx is not None else len(src_messages) - 1
    except (TypeError, ValueError):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid message_index"}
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
    base_title = app.session_ref["record"].title if app.session_ref.get("record") else "Сессия"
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
    current = app.session_ref.get("record")
    previews = app.load_image_previews(src_sid or (current.id if current is not None else ""))
    if previews:
        _atomic_write_text(app._preview_path(new_rec.id), json.dumps(previews, ensure_ascii=False))
    app.state = fork_state
    app.session_ref["record"] = new_rec
    app._file_ops.clear()
    app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK, {
        "ok": True,
        "session": _serialize_session_summary(new_rec),
        "messages": _serialize_messages_for_ui(app.state, app.load_image_previews(new_rec.id)),
        "status": app.snapshot_status(),
    }


def rename_session(app: "WebAppState", sid: str, data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    from vazir.web import _serialize_session_summary

    title = str(data.get("title", "") or "").strip()
    if not title:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Empty title"}
    rec = app.session_mgr.load(sid)
    if rec is None:
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Session not found"}
    rec.title = title[:80]
    app.session_mgr.save(rec)
    cur = app.session_ref.get("record")
    if cur is not None and cur.id == sid:
        cur.title = rec.title
        app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK, {
        "ok": True,
        "session": _serialize_session_summary(rec),
        "status": app.snapshot_status(),
    }


def delete_session(app: "WebAppState", sid: str) -> Tuple[int, Dict[str, Any]]:
    current = app.session_ref.get("record")
    with app._run_lock:
        sid_busy = sid in app._active_runs or (app._busy and not app._active_runs and current is not None and current.id == sid)
    if sid_busy:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент работает в этой сессии. Сначала остановите его."}
    ok = app.session_mgr.delete(sid)
    app.delete_image_previews(sid)
    if ok and app.session_ref.get("record") is not None and app.session_ref["record"].id == sid:
        app.session_ref["record"] = None
    return HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok}


def search_sessions_api(app: "WebAppState", query: str, workspace: str = "") -> Tuple[int, Dict[str, Any]]:
    all_recs = app.session_mgr.list_sessions()
    ws_set = sorted({r.workspace_path for r in all_recs if r.workspace_path})
    results = app.session_mgr.search_sessions(query, workspace=workspace, limit=80)
    return HTTPStatus.OK, {
        "ok": True,
        "query": query,
        "workspace": workspace,
        "total": len(results),
        "workspaces": ws_set,
        "results": results,
    }


def browse_workspace(app: "WebAppState", raw_path: str = "") -> Tuple[int, Dict[str, Any]]:
    cand = Path(raw_path.strip()).expanduser() if raw_path.strip() else app.root
    try:
        cur = cand.resolve()
    except OSError:
        cur = app.root
    if not cur.is_dir():
        cur = Path.home().resolve()
    dirs: List[Dict[str, str]] = []
    try:
        entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        for p in entries:
            if p.is_dir() and not p.name.startswith("."):
                dirs.append({"name": p.name, "path": str(p)})
            if len(dirs) >= 200:
                break
    except OSError:
        pass
    drives: List[str] = []
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            root_drv = Path(f"{letter}:\\")
            if root_drv.exists():
                drives.append(str(root_drv))
    else:
        drives = ["/"]
    parent = str(cur.parent) if cur.parent != cur else ""
    return HTTPStatus.OK, {
        "ok": True,
        "current": str(cur),
        "parent": parent,
        "home": str(Path.home().resolve()),
        "drives": drives,
        "dirs": dirs,
        "recent": app.recent_workspaces(),
    }


def switch_workspace_api(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    raw = str(data.get("path", "") or "").strip()
    if not raw:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите путь к папке воркспейса"}
    ok, msg = app.switch_workspace(Path(raw))
    code = HTTPStatus.OK if ok else (HTTPStatus.CONFLICT if "активной" in msg else HTTPStatus.BAD_REQUEST)
    return code, {"ok": ok, "message": msg, "error": "" if ok else msg, "status": app.snapshot_status()}


def search_sessions_api(app: "WebAppState", query: str, workspace: str = "") -> Tuple[int, Dict[str, Any]]:
    all_recs = app.session_mgr.list_sessions()
    ws_set = sorted({r.workspace_path for r in all_recs if r.workspace_path})
    results = app.session_mgr.search_sessions(query, workspace=workspace, limit=80)
    return HTTPStatus.OK, {
        "ok": True,
        "query": query,
        "workspace": workspace,
        "total": len(results),
        "workspaces": ws_set,
        "results": results,
    }


def browse_workspace(app: "WebAppState", raw_path: str = "") -> Tuple[int, Dict[str, Any]]:
    cand = Path(raw_path.strip()).expanduser() if raw_path.strip() else app.root
    try:
        cur = cand.resolve()
    except OSError:
        cur = app.root
    if not cur.is_dir():
        cur = Path.home().resolve()
    dirs: List[Dict[str, str]] = []
    try:
        entries = sorted(cur.iterdir(), key=lambda p: p.name.lower())
        for p in entries:
            if p.is_dir() and not p.name.startswith("."):
                dirs.append({"name": p.name, "path": str(p)})
            if len(dirs) >= 200:
                break
    except OSError:
        pass
    drives: List[str] = []
    if os.name == "nt":
        for letter in string.ascii_uppercase:
            root_drv = Path(f"{letter}:\\")
            if root_drv.exists():
                drives.append(str(root_drv))
    else:
        drives = ["/"]
    parent = str(cur.parent) if cur.parent != cur else ""
    return HTTPStatus.OK, {
        "ok": True,
        "current": str(cur),
        "parent": parent,
        "home": str(Path.home().resolve()),
        "drives": drives,
        "dirs": dirs,
        "recent": app.recent_workspaces(),
    }


def switch_workspace_api(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    raw = str(data.get("path", "") or "").strip()
    if not raw:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите путь к папке воркспейса"}
    ok, msg = app.switch_workspace(Path(raw))
    code = HTTPStatus.OK if ok else (HTTPStatus.CONFLICT if "активной" in msg else HTTPStatus.BAD_REQUEST)
    return code, {"ok": ok, "message": msg, "error": "" if ok else msg, "status": app.snapshot_status()}
