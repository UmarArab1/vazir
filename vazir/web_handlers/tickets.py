"""Обработчики бэклога тикетов (.ai/tickets) и просмотра веток vazir/*."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from vazir.backlog import _current_branch, _list_tickets, _slugify, import_github_tickets, run_backlog
from vazir.core.config import _atomic_write_text
from vazir.tools.github import gh_create_pr

if TYPE_CHECKING:
    from vazir.web import WebAppState

_SAFE_BRANCH_RE = re.compile(r"^vazir/[a-zA-Z0-9._/-]+$")


class _WebBacklogUI:
    def __init__(self, app: "WebAppState") -> None:
        self._app = app

    def show_info(self, msg: str) -> None:
        self._app.append_backlog_log("info", str(msg))

    def show_warning(self, msg: str) -> None:
        self._app.append_backlog_log("warn", str(msg))

    def show_error(self, msg: str) -> None:
        self._app.append_backlog_log("error", str(msg))


def _ticket_root(root: Path) -> Path:
    return (root / ".ai" / "tickets").resolve()


def _resolve_ticket_path(root: Path, filename: str) -> Tuple[Path, Path] | Tuple[None, None]:
    tdir = _ticket_root(root)
    clean_name = Path(filename).name
    if not clean_name or clean_name in (".", ".."):
        return None, None
    target = (tdir / clean_name).resolve()
    try:
        target.relative_to(tdir)
    except ValueError:
        return None, None
    return tdir, target


def list_tickets_payload(app: "WebAppState") -> Dict[str, Any]:
    tdir = _ticket_root(app.root)
    items: List[Dict[str, Any]] = []
    for p in _list_tickets(tdir):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
            stat = p.stat()
        except OSError:
            continue
        first_line = next((ln.strip().lstrip("#").strip() for ln in text.splitlines() if ln.strip()), p.stem)
        items.append({
            "filename": p.name,
            "title": first_line[:80],
            "content": text,
            "size": stat.st_size,
            "updated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
        })
    return {
        "ok": True,
        "tickets_dir": ".ai/tickets",
        "current_branch": _current_branch(app.root) or "",
        "tickets": items,
        "running": app._backlog_running,
        "logs": list(app._backlog_logs[-200:]),
        "last_exit_code": app._backlog_exit_code,
    }


def create_ticket(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    title = str(data.get("title", "") or "").strip()
    body = str(data.get("content", "") or "").strip()
    filename = str(data.get("filename", "") or "").strip()
    if not title and not body:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Укажите заголовок или описание тикета"}
    tdir = _ticket_root(app.root)
    tdir.mkdir(parents=True, exist_ok=True)
    if filename:
        clean_name = Path(filename).name
        if not clean_name.endswith((".md", ".txt")):
            clean_name += ".md"
    else:
        clean_name = f"{_slugify(title or body[:32])}.md"
    _, target = _resolve_ticket_path(app.root, clean_name)
    if target is None:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимое имя файла"}
    text = body if body.startswith("#") else (f"# {title}\n\n{body}\n" if title else f"{body}\n")
    _atomic_write_text(target, text)
    return HTTPStatus.OK, {"ok": True, "filename": target.name, **list_tickets_payload(app)}


def update_ticket(app: "WebAppState", filename: str, data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    _, target = _resolve_ticket_path(app.root, filename)
    if target is None:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимое имя файла"}
    if not target.is_file():
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Ticket not found"}
    content = data.get("content")
    if content is None:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing content"}
    _atomic_write_text(target, str(content))
    return HTTPStatus.OK, {"ok": True, "filename": target.name, **list_tickets_payload(app)}


def delete_ticket(app: "WebAppState", filename: str) -> Tuple[int, Dict[str, Any]]:
    _, target = _resolve_ticket_path(app.root, filename)
    if target is None:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid ticket name"}
    if not target.is_file():
        return HTTPStatus.NOT_FOUND, {"ok": False, "error": "Ticket not found"}
    target.unlink()
    return HTTPStatus.OK, list_tickets_payload(app)


def run_tickets_backlog(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    if app._busy or app._backlog_running:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент или backlog уже выполняется."}
    app._backlog_running = True
    app._backlog_logs.clear()
    app._backlog_exit_code = None
    app.broadcast("backlog", {"running": True, "logs": []})

    def _backlog_worker() -> None:
        ui_adapter: Any = _WebBacklogUI(app)
        try:
            rc = run_backlog(app.root, app.cfg, app.router, app.lsp, app.loop, ui_adapter)
            app._backlog_exit_code = rc
        except Exception as exc:
            app.append_backlog_log("error", f"Ошибка запуска backlog: {exc}")
            app._backlog_exit_code = 1
        finally:
            app._backlog_running = False
            app.broadcast("backlog", {
                "running": False,
                "exit_code": app._backlog_exit_code,
                "logs": list(app._backlog_logs[-200:]),
            })
            app.broadcast("state", app.snapshot_status())

    threading.Thread(target=_backlog_worker, daemon=True, name="vazir-web-backlog").start()
    return HTTPStatus.ACCEPTED, {"ok": True, "status": "started"}


def list_backlog_branches(app: "WebAppState") -> Dict[str, Any]:
    try:
        res = subprocess.run(
            [
                "git",
                "for-each-ref",
                "--sort=-committerdate",
                "--format=%(refname:short)|%(committerdate:relative)|%(subject)",
                "refs/heads/vazir/",
            ],
            cwd=app.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "branches": [], "base_branch": _current_branch(app.root) or ""}
    branches: List[Dict[str, str]] = []
    if res.returncode == 0:
        for ln in (res.stdout or "").splitlines():
            parts = ln.split("|", 2)
            if len(parts) == 3 and parts[0].strip():
                branches.append({
                    "name": parts[0].strip(),
                    "date": parts[1].strip(),
                    "subject": parts[2].strip(),
                })
    return {
        "ok": True,
        "base_branch": _current_branch(app.root) or "",
        "branches": branches,
    }


def get_branch_diff(app: "WebAppState", branch: str) -> Tuple[int, Dict[str, Any]]:
    bname = branch.strip()
    if not bname or ".." in bname or not _SAFE_BRANCH_RE.match(bname):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимое имя ветки"}
    base = _current_branch(app.root) or "HEAD"
    rev_range = f"{base}..{bname}"
    try:
        log_res = subprocess.run(
            ["git", "log", "--oneline", "-n", "15", rev_range],
            cwd=app.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        diff_res = subprocess.run(
            ["git", "diff", rev_range],
            cwd=app.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
    if diff_res.returncode != 0:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": (diff_res.stderr or "Не удалось получить diff ветки").strip()}
    return HTTPStatus.OK, {
        "ok": True,
        "branch": bname,
        "base": base,
        "log": (log_res.stdout or "").strip(),
        "diff": (diff_res.stdout or "").strip() or "Изменений относительно базовой ветки нет.",
    }
