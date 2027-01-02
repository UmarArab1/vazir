"""Хелпер форматирования коммитов и PR с поддержкой атрибуции (Co-authored-by, DCO, Bot, PR badge)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from vazir.core.config import AttributionConfig

PR_BADGE_FOOTER = (
    "---\n"
    "🤖 *Решено автономно с помощью [Vazir](https://github.com/UmarArab1/vazir) — Local Coding Agent.*"
)


def format_commit_message(
    base_msg: str,
    cfg: AttributionConfig,
    *,
    user_name: str = "",
    user_email: str = "",
) -> str:
    """Форматирует сообщение коммита с учётом Git trailers (DCO Signed-off-by и Co-authored-by)."""
    clean_msg = base_msg.strip()
    if cfg.mode == "stealth":
        return clean_msg
    trailers: List[str] = []
    if cfg.dco_signoff and user_name and user_email:
        trailer_dco = f"Signed-off-by: {user_name} <{user_email}>"
        if trailer_dco not in clean_msg:
            trailers.append(trailer_dco)
    if cfg.mode == "co_author" and cfg.co_author_name and cfg.co_author_email:
        trailer_co = f"Co-authored-by: {cfg.co_author_name} <{cfg.co_author_email}>"
        if trailer_co not in clean_msg:
            trailers.append(trailer_co)
    if not trailers:
        return clean_msg
    return f"{clean_msg}\n\n" + "\n".join(trailers)


def append_pr_badge(body: str, cfg: Optional[AttributionConfig] = None) -> str:
    """Добавляет бейдж Vazir в конец описания Pull Request при включённой настройке pr_badge."""
    clean_body = (body or "").rstrip()
    eff = cfg or AttributionConfig()
    if not eff.pr_badge or eff.mode == "stealth":
        return clean_body
    if "github.com/UmarArab1/vazir" in clean_body:
        return clean_body
    if not clean_body:
        return PR_BADGE_FOOTER
    return f"{clean_body}\n\n{PR_BADGE_FOOTER}"


def get_git_user_identity(root: Path) -> Tuple[str, str]:
    """Читает локальный git config user.name и user.email."""
    def _read_cfg(key: str) -> str:
        try:
            res = subprocess.run(
                ["git", "config", "--get", key],
                cwd=root,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            return (res.stdout or "").strip() if res.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    return _read_cfg("user.name"), _read_cfg("user.email")


def commit_with_attribution(
    root: Path,
    base_msg: str,
    cfg: AttributionConfig,
    *,
    extra_args: Optional[List[str]] = None,
) -> Tuple[bool, str, str]:
    """Выполняет git commit с применением режима атрибуции (co_author / stealth / bot) и DCO."""
    user_name, user_email = get_git_user_identity(root)
    bot_name = (cfg.co_author_name or "Vazir AI").strip()
    bot_email = (cfg.co_author_email or "vazir-ai[bot]@users.noreply.github.com").strip()
    eff_name = bot_name if cfg.mode == "bot" else user_name
    eff_email = bot_email if cfg.mode == "bot" else user_email

    full_msg = format_commit_message(
        base_msg,
        cfg,
        user_name=eff_name,
        user_email=eff_email,
    )
    cmd = ["git", "commit", "-m", full_msg, *(extra_args or [])]
    env: Dict[str, str] = os.environ.copy()
    if cfg.mode == "bot":
        cmd.extend(["--author", f"{bot_name} <{bot_email}>"])
        env["GIT_AUTHOR_NAME"] = bot_name
        env["GIT_AUTHOR_EMAIL"] = bot_email
        env["GIT_COMMITTER_NAME"] = bot_name
        env["GIT_COMMITTER_EMAIL"] = bot_email

    try:
        res = subprocess.run(
            cmd,
            cwd=root,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc), full_msg
    out = ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    return (res.returncode == 0), out, full_msg
