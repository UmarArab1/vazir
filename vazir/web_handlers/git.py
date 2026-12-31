"""Обработчики Git-статуса, диффов, пофайловых действий и авто-коммита."""

from __future__ import annotations

import subprocess
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from vazir.agent.router import LLMMessage
from vazir.context.mapper import GitDetector
from vazir.core.security import resolve_inside

if TYPE_CHECKING:
    from vazir.web import WebAppState


def parse_git_porcelain(root: Path) -> List[Dict[str, Any]]:
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain=v1"],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    items: List[Dict[str, Any]] = []
    for raw_ln in (res.stdout or "").splitlines():
        if len(raw_ln) < 4:
            continue
        code = raw_ln[:2]
        rel = raw_ln[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        items.append({
            "path": rel,
            "code": code.strip() or "M",
            "staged": code[0] not in (" ", "?"),
            "unstaged": code[1] != " " or code == "??",
            "untracked": code == "??",
        })
    return items


def get_git_status(app: "WebAppState") -> Tuple[int, Dict[str, Any]]:
    ok_s, summary = GitDetector.get_status_summary(app.root)
    changed = GitDetector.get_changed_files(app.root) or []
    ok_st, staged_diff = GitDetector.get_diff(app.root, staged=True)
    has_staged = ok_st and staged_diff != "Изменений (diff) нет."
    return HTTPStatus.OK if ok_s else HTTPStatus.BAD_REQUEST, {
        "ok": ok_s,
        "summary": summary,
        "changed": changed,
        "files": parse_git_porcelain(app.root),
        "has_staged": has_staged,
        "staged_diff": staged_diff if has_staged else "",
    }


def handle_git_action(app: "WebAppState", data: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    if app._busy:
        return HTTPStatus.CONFLICT, {"ok": False, "error": "Агент выполняет задачу. Сначала остановите её."}
    action = str(data.get("action", "") or "").strip().lower()
    rel_path = str(data.get("path", "") or "").strip()

    def _validate_rel(p: str) -> Optional[str]:
        if not p or resolve_inside(app.root, p) is None:
            return None
        return p

    if action == "stage_all":
        res = subprocess.run(["git", "add", "-A"], cwd=app.root, capture_output=True, encoding="utf-8", errors="replace")
        ok_g = res.returncode == 0
        return (
            HTTPStatus.OK if ok_g else HTTPStatus.BAD_REQUEST,
            {"ok": ok_g, "message": (res.stdout or res.stderr or "Изменения добавлены в stage").strip()},
        )
    if action in ("stage_file", "unstage_file", "revert_file"):
        safe_rel = _validate_rel(rel_path)
        if not safe_rel:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Недопустимый путь файла"}
        if action == "stage_file":
            cmd = ["git", "add", "--", safe_rel]
        elif action == "unstage_file":
            cmd = ["git", "reset", "HEAD", "--", safe_rel]
        else:
            cmd = ["git", "checkout", "--", safe_rel]
        res = subprocess.run(cmd, cwd=app.root, capture_output=True, encoding="utf-8", errors="replace")
        ok_f = res.returncode == 0
        return (
            HTTPStatus.OK if ok_f else HTTPStatus.BAD_REQUEST,
            {"ok": ok_f, "message": (res.stdout or res.stderr or f"{action}: {safe_rel}").strip()},
        )
    if action == "generate":
        ok_st, diff_out = GitDetector.get_diff(app.root, staged=True)
        if not ok_st or diff_out == "Изменений (diff) нет.":
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Нет staged-изменений. Выполните Stage All или добавьте файл."}
        candidates = app.router.fast_models() or app.router.available_models()
        if not candidates:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Нет доступных моделей для генерации."}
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
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Не удалось сгенерировать сообщение коммита."}
        return HTTPStatus.OK, {"ok": True, "message": commit_msg}
    if action == "commit":
        commit_msg = str(data.get("message", "") or "").strip()
        if not commit_msg:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Пустое сообщение коммита"}
        res = subprocess.run(["git", "commit", "-m", commit_msg], cwd=app.root, capture_output=True, encoding="utf-8", errors="replace")
        out_txt = (res.stdout or res.stderr or "").strip()
        ok_c = res.returncode == 0
        return (
            HTTPStatus.OK if ok_c else HTTPStatus.BAD_REQUEST,
            {"ok": ok_c, "message": out_txt or f"Коммит создан: {commit_msg}"},
        )
    return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Unknown git action"}
