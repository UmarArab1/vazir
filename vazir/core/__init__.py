"""Ядро vazir: конфигурация, безопасность путей и чекпоинты/откаты."""

from vazir.core.config import (
    AI_DIR_NAME,
    BACKUP_DIR_NAME,
    CODE_EXTENSIONS,
    COMMAND_TIMEOUT,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_FILES,
    MAX_CHECKPOINTS,
    MAX_NOTES_BYTES,
    MAX_TEXT_BYTES,
    SAFE_COMMAND_PREFIXES,
    SECRET_EXTENSIONS,
    SECRET_FILES_PATTERNS,
    SHELL_META,
    BudgetConfig,
    ModelConfig,
    ProjectConfig,
    VazirConfig,
    load_config,
)
from vazir.core.safety import SafetyManager
from vazir.core.security import is_allowed, is_secret, resolve_inside

__all__ = [
    "AI_DIR_NAME",
    "BACKUP_DIR_NAME",
    "CODE_EXTENSIONS",
    "COMMAND_TIMEOUT",
    "DEFAULT_IGNORE_DIRS",
    "DEFAULT_IGNORE_FILES",
    "MAX_CHECKPOINTS",
    "MAX_NOTES_BYTES",
    "MAX_TEXT_BYTES",
    "SAFE_COMMAND_PREFIXES",
    "SECRET_EXTENSIONS",
    "SECRET_FILES_PATTERNS",
    "SHELL_META",
    "BudgetConfig",
    "ModelConfig",
    "ProjectConfig",
    "SafetyManager",
    "VazirConfig",
    "is_allowed",
    "is_secret",
    "load_config",
    "resolve_inside",
]
