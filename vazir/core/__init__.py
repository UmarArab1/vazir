"""Ядро vazir: конфигурация, безопасность путей и чекпоинты/откаты."""

from vazir.core.config import (
    AI_DIR_NAME,
    BACKUP_DIR_NAME,
    CODE_EXTENSIONS,
    COMMAND_TIMEOUT,
    DEFAULT_CLI_SYSTEM_PROMPT,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_FILES,
    MAX_CHECKPOINTS,
    MAX_NOTES_BYTES,
    MAX_TEXT_BYTES,
    MODEL_SELECTION_MODES,
    PROJECT_CONFIG_DIR_NAME,
    PROMPT_MODES,
    SAFE_COMMAND_PREFIXES,
    SECRET_EXTENSIONS,
    SECRET_FILES_PATTERNS,
    SHELL_META,
    BudgetConfig,
    ModelConfig,
    ProjectConfig,
    PromptsConfig,
    UIConfig,
    VazirConfig,
    discover_ollama_models,
    ensure_user_configs,
    load_config,
    merge_ollama_models,
    save_cli_config,
    save_models_config,
    save_prompts_config,
    user_config_dir,
)
from vazir.core.safety import SafetyManager
from vazir.core.security import is_allowed, is_secret, resolve_inside
from vazir.core.sessions import SessionManager, SessionRecord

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
    "DEFAULT_CLI_SYSTEM_PROMPT",
    "MODEL_SELECTION_MODES",
    "PROJECT_CONFIG_DIR_NAME",
    "PROMPT_MODES",
    "BudgetConfig",
    "ModelConfig",
    "ProjectConfig",
    "PromptsConfig",
    "SafetyManager",
    "SessionManager",
    "SessionRecord",
    "UIConfig",
    "VazirConfig",
    "DoctorCheck",
    "discover_ollama_models",
    "ensure_user_configs",
    "format_doctor_report",
    "is_allowed",
    "is_secret",
    "load_config",
    "merge_ollama_models",
    "resolve_inside",
    "run_doctor",
    "save_cli_config",
    "save_models_config",
    "save_prompts_config",
    "user_config_dir",
]


def __getattr__(name: str):
    if name in ("DoctorCheck", "format_doctor_report", "run_doctor"):
        from vazir.core import doctor

        return getattr(doctor, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
