"""Обработчики фоновых задач (bg_tasks) и просмотра их логов."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Tuple

from vazir.tools.runner import ExecutionRunner

if TYPE_CHECKING:
    from vazir.web import WebAppState


def list_tasks(app: "WebAppState") -> Dict[str, Any]:
    return {"ok": True, "tasks": app.loop.bg_tasks.list_tasks()}


def get_task_logs(app: "WebAppState", task_id: str, tail: int = 120) -> Tuple[int, Dict[str, Any]]:
    safe_tail = max(10, min(400, tail))
    ok, output = app.loop.bg_tasks.task_output(task_id, tail=safe_tail)
    tasks = app.loop.bg_tasks.list_tasks()
    meta = next((t for t in tasks if t.get("id") == task_id), None)
    return HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {
        "ok": ok,
        "id": task_id,
        "output": output,
        "running": bool(meta.get("running")) if meta else False,
        "status": str(meta.get("status", "")) if meta else "",
        "command": str(meta.get("command", "")) if meta else "",
    }


def stop_task(app: "WebAppState", task_id: str) -> Tuple[int, Dict[str, Any]]:
    ok, msg = app.loop.bg_tasks.stop_task(task_id, app.root, access_level=app.loop.access_level)
    app.broadcast("state", app.snapshot_status())
    return HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok, "message": msg}


def console_status(app: "WebAppState") -> Dict[str, Any]:
    return app.terminal.status()


def console_start(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    shell_id = str(data.get("shell", "") or "").strip()
    raw_cwd = str(data.get("cwd", "") or "").strip()
    cwd_p = Path(raw_cwd).expanduser() if raw_cwd else app.root
    if not cwd_p.is_dir():
        cwd_p = app.root
    ok, msg = app.terminal.start(shell_id, cwd=cwd_p)
    st = app.terminal.status()
    return (HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST), {**st, "ok": ok, "message": msg}


def console_restart(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    shell_id = str(data.get("shell", "") or "").strip()
    raw_cwd = str(data.get("cwd", "") or "").strip()
    cwd_p = Path(raw_cwd).expanduser() if raw_cwd else app.terminal.cwd
    if not cwd_p.is_dir():
        cwd_p = app.root
    ok, msg = app.terminal.restart(shell_id, cwd=cwd_p)
    st = app.terminal.status()
    return (HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST), {**st, "ok": ok, "message": msg}


def console_input(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    raw = str(data.get("data", ""))
    append_nl = bool(data.get("append_newline", False))
    if not app.terminal.status()["running"]:
        ok_s, msg_s = app.terminal.start(cwd=app.root)
        if not ok_s:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": msg_s}
    ok, err = app.terminal.write(raw, append_newline=append_nl)
    return (HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST), {"ok": ok, "error": err}


def console_resize(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    try:
        cols = int(data.get("cols", 100))
        rows = int(data.get("rows", 24))
    except (TypeError, ValueError):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid cols/rows"}
    app.terminal.resize(cols, rows)
    return HTTPStatus.OK, {"ok": True}


def console_interrupt(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    ok, msg = app.terminal.interrupt()
    return (HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST), {"ok": ok, "message": msg}


def console_clear(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    app.terminal.clear_scrollback()
    return HTTPStatus.OK, {"ok": True}


def run_console_command(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    cmd = str(data.get("command", "") or "").strip()
    if not cmd:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Пустая команда"}

    if cmd.lower() == "clear":
        app.terminal.clear_scrollback()
        return HTTPStatus.OK, {"ok": True, "clear": True, "cwd": str(app.terminal.cwd)}

    # Встроенные быстрые slash-команды прямо из веб-консоли
    if cmd.startswith("/"):
        head, _, _ = cmd.partition(" ")
        low = head.lower()
        if low == "/cost":
            st = app.state
            out = (
                f"Шагов: {st.total_steps} | Токены: ↑{st.total_input_tokens} ↓{st.total_output_tokens} "
                f"(cache={st.total_cached_tokens}, think={st.total_thinking_tokens}) | "
                f"Стоимость: ${st.total_cost_usd:.4f}"
            )
            return HTTPStatus.OK, {"ok": True, "sync": True, "output": out, "cwd": str(app.terminal.cwd)}
        if low == "/models":
            rows, missing = app.router.model_table_data()
            lines = [f"{r['idx']}. {r['model']} ({r['provider']}) [{r['tier']}, {r['status']}]" for r in rows]
            if missing:
                lines.append("Нет ключей: " + ", ".join(missing))
            return HTTPStatus.OK, {"ok": True, "sync": True, "output": "\n".join(lines) or "Нет моделей.", "cwd": str(app.terminal.cwd)}
        if low == "/compact":
            ok_c, msg_c = app.loop.compact_history(app.state)
            app.broadcast("state", app.snapshot_status())
            return HTTPStatus.OK if ok_c else HTTPStatus.BAD_REQUEST, {"ok": ok_c, "sync": True, "output": msg_c, "cwd": str(app.terminal.cwd)}
        if low == "/undo":
            ok_u, msg_u = app.loop.undo_last_task(app.state)
            app.broadcast("state", app.snapshot_status())
            return HTTPStatus.OK if ok_u else HTTPStatus.BAD_REQUEST, {"ok": ok_u, "sync": True, "output": msg_u, "cwd": str(app.terminal.cwd)}
        if low == "/pwd":
            return HTTPStatus.OK, {"ok": True, "sync": True, "output": str(app.terminal.cwd), "cwd": str(app.terminal.cwd)}
        if low == "/help":
            out = "Системная консоль (как в VS Code): любая команда выполняется в живом shell. Slash: /cost, /models, /compact, /undo, /pwd, clear."
            return HTTPStatus.OK, {"ok": True, "sync": True, "output": out, "cwd": str(app.terminal.cwd)}
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Неизвестная slash-команда: {head}. Справка: /help"}

    denied = ExecutionRunner.is_denied(cmd, app.cfg.project.denied_command_patterns)
    if denied is not None:
        return HTTPStatus.FORBIDDEN, {"ok": False, "error": f"Команда заблокирована правилом безопасности: '{denied}'"}

    if not app.terminal.status()["running"]:
        ok_s, msg_s = app.terminal.start(cwd=app.root)
        if not ok_s:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": msg_s}
    ok_w, err_w = app.terminal.write(cmd, append_newline=True)
    if not ok_w:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err_w}
    return HTTPStatus.ACCEPTED, {"ok": True, "status": "sent", "cwd": str(app.terminal.cwd)}


def stop_console_command(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    ok, msg = app.terminal.stop()
    return HTTPStatus.OK, {"ok": ok, "message": msg}
