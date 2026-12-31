"""Фильтры безопасности путей и секретов."""

import json
from datetime import datetime
from pathlib import Path
from typing import Optional

from vazir.core.config import BACKUP_DIR_NAME, SECRET_EXTENSIONS, SECRET_FILES_PATTERNS, user_config_dir

_SENSITIVE_HOST_DIRS = frozenset({
    '.ssh', '.gnupg', '.aws', '.kube', '.password-store',
    '1password', 'bitwarden', 'keepass',
})
_SENSITIVE_HOST_FILES = frozenset({
    'login data', 'cookies', 'local state', 'key4.db', 'logins.json',
    'shadow', 'sudoers', 'sam', 'security',
})


def is_secret(p: Path) -> bool:
    """Проверяет, является ли файл секретом (.env, приватные ключи, credentials)."""
    if any(part.lower() in {'.ssh', '.gnupg', '.aws'} for part in p.parts[:-1]):
        return True
    name = p.name.lower()
    if name in SECRET_FILES_PATTERNS or p.suffix.lower() in SECRET_EXTENSIONS:
        return True
    return name.startswith('.env') and not name.endswith(('.example', '.sample', '.template'))


def is_host_sensitive(p: Path) -> bool:
    """Блокирует системные секреты, ключи и хранилища браузеров при доступе уровня host-read/full-control."""
    if is_secret(p):
        return True
    parts_low = [part.lower() for part in p.parts]
    if any(part in _SENSITIVE_HOST_DIRS for part in parts_low):
        return True
    if ".docker" in parts_low and p.name.lower() == "config.json":
        return True
    if p.name.lower() in _SENSITIVE_HOST_FILES:
        return True
    return False


def is_allowed(root: Path, p: Path) -> bool:
    """Путь внутри проекта, не секрет и не служебный каталог бэкапов."""
    if p == root or not p.is_relative_to(root) or is_secret(p):
        return False
    return BACKUP_DIR_NAME not in p.relative_to(root).parts


def resolve_inside(root: Path, rel: str) -> Optional[Path]:
    """Безопасно разрешает относительный путь внутри корня проекта."""
    if not rel:
        return None
    # resolve() вместо startswith(): '/proj2' не должен считаться внутри '/proj'
    p = (root / rel).resolve()
    return p if is_allowed(root, p) else None


def resolve_host_path(root: Path, raw_path: str, *, access_level: str = "repo") -> Optional[Path]:
    """Разрешает путь с учётом уровня доступа (repo | host-read | full-control)."""
    if access_level == "repo":
        return resolve_inside(root, raw_path)
    if not raw_path or not raw_path.strip():
        return None
    cand = Path(raw_path.strip()).expanduser()
    resolved = cand.resolve() if cand.is_absolute() else (root / cand).resolve()
    if BACKUP_DIR_NAME in resolved.parts or is_host_sensitive(resolved):
        return None
    return resolved


def log_system_action(root: Path, action: str, detail: str, *, access_level: str = "repo") -> None:
    """Пишет аудит-запись системных/хостовых операций в ~/.config/vazir/audit.log."""
    try:
        log_dir = user_config_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "root": str(root),
            "access_level": access_level,
            "action": action,
            "detail": detail[:500],
        }
        with open(log_dir / "audit.log", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass
