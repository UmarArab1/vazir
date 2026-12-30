"""Фильтры безопасности путей и секретов."""

from pathlib import Path
from typing import Optional

from vazir.core.config import BACKUP_DIR_NAME, SECRET_EXTENSIONS, SECRET_FILES_PATTERNS


def is_secret(p: Path) -> bool:
    """Проверяет, является ли файл секретом (.env, приватные ключи, credentials)."""
    if any(part.lower() in {'.ssh', '.gnupg', '.aws'} for part in p.parts[:-1]):
        return True
    name = p.name.lower()
    if name in SECRET_FILES_PATTERNS or p.suffix.lower() in SECRET_EXTENSIONS:
        return True
    return name.startswith('.env') and not name.endswith(('.example', '.sample', '.template'))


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
