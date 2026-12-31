"""Обработчики фоновых задач (bg_tasks) и просмотра их логов."""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Dict, Tuple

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
