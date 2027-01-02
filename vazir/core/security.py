"""Фильтры безопасности путей и секретов."""

import json
import re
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


_SECRET_TOKEN_PATTERNS = (
    re.compile(r'\bsk-(?:proj-|ant-|svcacct-|or-v1-|or-)?[A-Za-z0-9_-]{20,}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}\b'),
    re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,}\b'),
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{25,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'(?i)(authorization:\s*bearer\s+|bearer\s+)([A-Za-z0-9._\-+/=]{24,})'),
)


def redact_secrets(text: str, *, root: Optional[Path] = None) -> str:
    """Маскирует API-ключи и секреты из .env перед передачей вывода инструмента в LLM."""
    if not text:
        return text
    out = text
    for pat in _SECRET_TOKEN_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(r'\1[REDACTED]', out)
        else:
            out = pat.sub('[REDACTED]', out)
    if root is not None:
        env_file = root / ".env"
        if env_file.is_file():
            try:
                if env_file.stat().st_size <= 65_536:
                    for raw_ln in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        ln = raw_ln.strip()
                        if not ln or ln.startswith("#") or "=" not in ln:
                            continue
                        _, _, val = ln.partition("=")
                        val = val.strip().strip("\"'")
                        if len(val) >= 8 and val not in ("changeme", "localhost", "127.0.0.1") and val in out:
                            out = out.replace(val, "[REDACTED_ENV]")
            except OSError:
                pass
    cred_file = user_config_dir() / "credentials.json"
    if cred_file.is_file():
        try:
            if cred_file.stat().st_size <= 65_536:
                raw_creds = json.loads(cred_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw_creds, dict):
                    for k, v in raw_creds.items():
                        sv = str(v).strip()
                        if (
                            not str(k).endswith(("_URL", "_HOST"))
                            and len(sv) >= 8
                            and not sv.startswith(("http://", "https://"))
                            and sv in out
                        ):
                            out = out.replace(sv, "[REDACTED]")
        except (OSError, ValueError):
            pass
    return out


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
