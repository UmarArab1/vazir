"""Обработчики бэклога тикетов (.ai/tickets) и просмотра веток vazir/*."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

import json
from vazir.agent.loop import AgentLoop
from vazir.backlog import _current_branch, _list_tickets, _slugify, import_github_tickets, run_backlog
from vazir.core.config import _atomic_write_text
from vazir.tools.git_commit_helper import format_commit_message, get_git_user_identity
from vazir.tools.github import gh_create_pr
from vazir.tools.lsp import LSPManager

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
    pending = None
    if app._pending_confirm is not None:
        pending = {
            "id": app._pending_confirm["id"],
            "kind": app._pending_confirm["kind"],
            "title": app._pending_confirm["title"],
            "detail": app._pending_confirm["detail"],
            "session_id": app._pending_confirm.get("session_id", ""),
            "tainted": bool(app.state.untrusted_external),
        }
    return {
        "ok": True,
        "tickets_dir": ".ai/tickets",
        "current_branch": _current_branch(app.root) or "",
        "tickets": items,
        "running": app._backlog_running,
        "logs": list(app._backlog_logs[-200:]),
        "last_exit_code": app._backlog_exit_code,
        "pending_confirm": pending,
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


def run_tickets_backlog(app: "WebAppState", data: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
    if app._busy or app._backlog_running:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент или backlog уже выполняется."}
    opts = data or {}
    adv_flag = bool(opts.get("adversarial", False))
    use_wt = bool(opts.get("worktree", False))
    target_ticket = str(opts.get("ticket", "") or "").strip() or None

    app._backlog_running = True
    app._backlog_logs.clear()
    app._backlog_exit_code = None
    app.broadcast("backlog", {"running": True, "logs": []})

    def _backlog_event(kind: str, message: str) -> None:
        if kind in ("tool_output", "thinking_end", "thinking_stream_end", "stream_end"):
            return
        if kind == "thinking_start":
            app.append_backlog_log("info", "Модель размышляет...")
            return
        if kind == "adversarial":
            try:
                adv_obj = json.loads(message)
                msg_txt = str(adv_obj.get("message") or adv_obj.get("status") or message)
            except ValueError:
                msg_txt = message
            app.append_backlog_log("info", f"[adversarial] {msg_txt}")
            return
        if kind in ("budget", "limit", "cancelled"):
            app.append_backlog_log("warn", message)
            return
        if kind == "diff":
            return
        if message:
            lvl = "error" if (kind == "tool_result" and ": FAIL" in message) else "info"
            app.append_backlog_log(lvl, f"[{kind}] {message}")

    def _backlog_confirm(cmd: str) -> bool:
        return app._request_confirm(
            "command", cmd, session_id="__backlog__", session_title="Backlog"
        ) in ("allow", "allow_all")

    def _backlog_edit_confirm(summary: str, diff_text: str) -> str:
        choice = app._request_confirm(
            "edit", summary, diff_text, session_id="__backlog__", session_title="Backlog"
        )
        if choice in ("allow_all", "allow"):
            return choice
        return "skip"

    def _backlog_worker() -> None:
        ui_adapter: Any = _WebBacklogUI(app)
        backlog_lsp = LSPManager(app.root)
        backlog_loop = AgentLoop(
            app.root,
            app.cfg,
            router=app.router,
            lsp=backlog_lsp,
            mcp=app.loop.mcp,
            extensions=app.loop.extensions,
            trust_project_extensions=app.loop.trust_project_extensions,
            on_event=_backlog_event,
            confirm_fn=_backlog_confirm,
            edit_confirm_fn=_backlog_edit_confirm,
            ask_fn=None,
            auto_confirm=app.loop.auto_confirm,
            confirm_edits=app.loop.confirm_edits,
            plan_mode=False,
            access_level=app.loop.access_level,
            close_lsp_on_finish=False,
            close_mcp_on_finish=False,
        )
        try:
            rc = run_backlog(
                app.root,
                app.cfg,
                app.router,
                backlog_lsp,
                backlog_loop,
                ui_adapter,
                use_worktree=use_wt,
                adversarial=adv_flag,
                target_ticket=target_ticket,
                close_resources=False,
            )
            app._backlog_exit_code = rc
        except Exception as exc:
            app.append_backlog_log("error", f"Ошибка запуска backlog: {exc}")
            app._backlog_exit_code = 1
        finally:
            backlog_lsp.close_all()
            backlog_loop.bg_tasks.stop_all()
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


def import_github_to_tickets(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    label = str(data.get("label", "") or "").strip()
    repo = str(data.get("repo", "") or "").strip()
    raw_limit = data.get("limit", 10)
    try:
        limit = max(1, min(50, int(raw_limit)))
    except (TypeError, ValueError):
        limit = 10
    ok, created, msg = import_github_tickets(app.root, label=label, repo=repo, limit=limit)
    if not ok:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": msg}
    return HTTPStatus.OK, {
        "ok": True,
        "imported": [p.name for p in created],
        "message": msg,
        **list_tickets_payload(app),
    }


def create_branch_pr(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    bname = str(data.get("branch", "") or "").strip()
    if not bname or ".." in bname or not _SAFE_BRANCH_RE.match(bname):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимое имя ветки"}
    title = str(data.get("title", "") or f"Backlog: {bname}").strip()
    body = str(data.get("body", "") or "").strip()
    draft = bool(data.get("draft", True))
    base = str(data.get("base", "") or (_current_branch(app.root) or "")).strip()
    ok, msg = gh_create_pr(
        title,
        body=body,
        base=base,
        head=bname,
        draft=draft,
        root=app.root,
        confirm_fn=lambda _: True,
        attribution=app.cfg.attribution,
    )
    if not ok:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": msg}
    return HTTPStatus.OK, {"ok": True, "branch": bname, "message": msg}


def merge_branch(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    bname = str(data.get("branch", "") or "").strip()
    if not bname or ".." in bname or not _SAFE_BRANCH_RE.match(bname):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимое имя ветки"}
    if app._busy or app._backlog_running:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент или backlog сейчас выполняется."}
    cur = _current_branch(app.root) or ""
    if cur and bname == cur:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Нельзя выполнить merge текущей ветки в саму себя"}
    try:
        st_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=app.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
    if st_res.returncode != 0:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": (st_res.stderr or "Не удалось проверить git status").strip()}
    if (st_res.stdout or "").strip():
        return HTTPStatus.CONFLICT, {
            "ok": False,
            "error": "Рабочее дерево содержит незакоммиченные изменения. Закоммитьте или очистите их перед merge.",
        }
    u_name, u_email = get_git_user_identity(app.root)
    merge_msg = format_commit_message(
        f"Merge branch '{bname}'",
        app.cfg.attribution,
        user_name=u_name,
        user_email=u_email,
    )
    try:
        m_res = subprocess.run(
            ["git", "merge", "--no-ff", "-m", merge_msg, bname],
            cwd=app.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
    if m_res.returncode != 0:
        subprocess.run(["git", "merge", "--abort"], cwd=app.root, capture_output=True, timeout=15)
        err = (m_res.stderr or m_res.stdout or "Ошибка merge ветки").strip()
        return HTTPStatus.CONFLICT, {"ok": False, "error": err}
    return HTTPStatus.OK, {
        "ok": True,
        "branch": bname,
        "base": cur,
        "message": f"Ветка {bname} успешно влита в {cur or 'текущую ветку'}",
    }


def delete_branch(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    bname = str(data.get("branch", "") or "").strip()
    if not bname or ".." in bname or not _SAFE_BRANCH_RE.match(bname):
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимое имя ветки"}
    cur = _current_branch(app.root) or ""
    if cur and bname == cur:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Нельзя удалить текущую активную ветку"}
    try:
        d_res = subprocess.run(
            ["git", "branch", "-D", bname],
            cwd=app.root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
    if d_res.returncode != 0:
        err = (d_res.stderr or d_res.stdout or "Не удалось удалить ветку").strip()
        return HTTPStatus.BAD_REQUEST, {"ok": False, "error": err}
    return HTTPStatus.OK, {
        "ok": True,
        "branch": bname,
        "message": f"Ветка {bname} удалена",
    }
