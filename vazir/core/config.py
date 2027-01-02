"""Конфигурация моделей, лимитов бюджета, правил проекта и базовых констант."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


def _resolve_defaults_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "vazir" / "defaults"
        if bundled.is_dir():
            return bundled
    return Path(__file__).resolve().parent.parent / "defaults"


_DEFAULTS_DIR = _resolve_defaults_dir()


def _load_default_text(filename: str, fallback: str) -> str:
    path = _DEFAULTS_DIR / filename
    try:
        text = path.read_text(encoding='utf-8-sig').strip()
        return text or fallback
    except OSError:
        return fallback


def _load_default_json(filename: str) -> Dict[str, Any]:
    path = _DEFAULTS_DIR / filename
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_SECURITY_DEFAULTS = _load_default_json("security.json")
_MODELS_DEFAULTS = _load_default_json("models.json")
_CLI_DEFAULTS = _load_default_json("cli.json")
_PROMPTS_DEFAULTS = _load_default_json("prompts.json")

DEFAULT_IGNORE_DIRS: Set[str] = set(_SECURITY_DEFAULTS.get("ignore_dirs") or {
    '.git', '.svn', '.hg', '__pycache__', 'node_modules', 'build', 'dist',
    'venv', '.venv', 'env', '.idea', '.vscode', 'obj', 'bin', '.dart_tool',
    '.gradle', 'gradle', 'target', 'vendor', 'Pods', '.next', '.nuxt',
    'coverage', '.pytest_cache', '.mypy_cache', '.ai_backups', '.ai',
    'AppData', 'Application Data', 'Local Settings', 'Cookies',
    'NetHood', 'PrintHood', 'Recent', 'SendTo', 'Templates', 'Start Menu',
})

DEFAULT_IGNORE_FILES: Set[str] = set(_SECURITY_DEFAULTS.get("ignore_files") or {
    'package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', 'composer.lock',
    'Cargo.lock', 'poetry.lock', 'Gemfile.lock', 'pubspec.lock',
})

SECRET_FILES_PATTERNS: Set[str] = set(_SECURITY_DEFAULTS.get("secret_files") or {
    '.env', '.env.local', '.env.development', '.env.dev', '.env.staging',
    '.env.test', '.env.production', '.env.prod', 'id_rsa', 'id_ed25519',
    'id_dsa', 'id_ecdsa', 'serviceaccountkey.json', 'credentials.json',
    '.npmrc', '.pypirc', '.netrc',
})
SECRET_EXTENSIONS: Set[str] = set(_SECURITY_DEFAULTS.get("secret_extensions") or {
    '.pem', '.key', '.p12', '.pfx', '.keystore', '.jks',
})

CODE_EXTENSIONS: Set[str] = set(_SECURITY_DEFAULTS.get("code_extensions") or {
    '.dart', '.py', '.js', '.jsx', '.ts', '.tsx', '.vue', '.svelte',
    '.html', '.css', '.scss', '.go', '.rs', '.java', '.kt', '.kts',
    '.scala', '.groovy', '.gradle', '.c', '.cpp', '.h', '.hpp', '.cc',
    '.cs', '.swift', '.php', '.rb', '.json', '.yaml', '.yml', '.toml',
    '.xml', '.sql', '.md', '.proto', '.asm', '.s', '.ld', '.glsl', '.vert',
    '.frag', '.sh', '.bat', '.ps1',
})

SAFE_COMMAND_PREFIXES: Set[str] = set(_SECURITY_DEFAULTS.get("safe_command_prefixes") or {
    'make', 'ninja', 'cmake', 'pytest', 'python -m unittest', 'npm test',
    'npm run', 'cargo test', 'cargo check', 'cargo build',
    'flutter test', 'flutter analyze', 'flutter build', 'go test', 'go vet',
    'golangci-lint', 'tsc', 'ruff', 'black --check', 'mvn test',
    'gradle test', 'git diff', 'git status',
})

PLAN_SAFE_COMMANDS: Tuple[str, ...] = tuple(_SECURITY_DEFAULTS.get("plan_safe_commands") or (
    "git status", "git diff", "git log", "pytest", "python -m unittest",
    "ruff", "black --check", "go vet", "flutter analyze", "tsc",
))

DENIED_COMMAND_PATTERNS: Set[str] = set(_SECURITY_DEFAULTS.get("denied_command_patterns") or {
    "rm -rf /", "rm -rf ~", "git reset --hard", "git push --force",
    "git push -f", "git clean -fd", "mkfs", "dd if=",
})

SHELL_META = re.compile(r'[;&|`$<>\r\n\x00]')

BACKUP_DIR_NAME = ".ai_backups"
AI_DIR_NAME = ".ai"
PROJECT_CONFIG_DIR_NAME = ".vazir"
CONFIG_FILE_CANDIDATES: Tuple[str, ...] = (
    ".vazir.json",
    ".ai/config.json",
    ".vazir.toml",
    ".ai/config.toml",
)
MODEL_SELECTION_MODES: Tuple[str, ...] = ("auto", "primary", "fast", "smart", "manual")
PROMPT_MODES: Tuple[str, ...] = ("default", "custom")
THINKING_LEVELS: Tuple[str, ...] = ("auto", "off", "low", "medium", "high")
ACCESS_LEVELS: Tuple[str, ...] = ("repo", "host-read", "full-control")
ATTRIBUTION_MODES: Tuple[str, ...] = ("co_author", "stealth", "bot")
ACCESS_LEVEL_ALIASES: Dict[str, str] = {
    "repo": "repo",
    "workspace": "repo",
    "safe": "repo",
    "host-read": "host-read",
    "inspect": "host-read",
    "read": "host-read",
    "full-control": "full-control",
    "full": "full-control",
    "unrestricted": "full-control",
}
ACCESS_LEVEL_LABELS: Dict[str, str] = {
    "repo": "WORKSPACE",
    "host-read": "INSPECT",
    "full-control": "FULL",
}


def normalize_access_level(raw: str) -> Optional[str]:
    """Нормализует уровни доступа (workspace/inspect/full и совместимые алиасы repo/host-read/full-control)."""
    return ACCESS_LEVEL_ALIASES.get(raw.strip().lower())


def access_level_label(level: str) -> str:
    norm = normalize_access_level(level) or "repo"
    return ACCESS_LEVEL_LABELS.get(norm, norm.upper())
REPO_RULE_FILES: Tuple[str, ...] = tuple(_SECURITY_DEFAULTS.get("repo_rule_files") or ("VAZIR.md", "AGENTS.md"))
COMPAT_RULE_FILES: Tuple[str, ...] = tuple(_SECURITY_DEFAULTS.get("compat_rule_files") or ("CLAUDE.md", "GEMINI.md"))

DEFAULT_CLI_SYSTEM_PROMPT = _load_default_text(
    "system_prompt.md",
    "You are vazir, an autonomous coding agent operating inside a local repository via CLI. "
    "Explore first with get_map, find_files, get_skeleton (supports with_deps and returns line ranges), "
    "grep, and read_file; for code analysis, review, or explanation questions without edits, read the relevant "
    "source files before answering and do not run tests unless asked or after making edits; "
    "prefer apply_patch (search/replace, edits array, or start_line/end_line), replace_symbol, and move_file for targeted changes; "
    "verify edits via LSP feedback and run_command (tests/linters) before finishing; stay concise.",
)

DEFAULT_COOLDOWN_SEC = max(0, int(_MODELS_DEFAULTS.get("cooldown_sec", 90)))
GEMINI_THINKING_BUDGETS: Dict[str, int] = {
    str(k): int(v)
    for k, v in (_MODELS_DEFAULTS.get("gemini_thinking_budgets") or {
        "off": 0, "low": 1024, "medium": 4096, "high": 16384,
    }).items()
}
ANTHROPIC_THINKING_BUDGETS: Dict[str, int] = {
    str(k): int(v)
    for k, v in (_MODELS_DEFAULTS.get("anthropic_thinking_budgets") or {
        "low": 1024, "medium": 4096, "high": 12288,
    }).items()
}

DEFAULT_SUMMARY_SYSTEM_PROMPT = str(
    _PROMPTS_DEFAULTS.get("summary_system_prompt") or "You concisely summarize coding agent logs."
)
DEFAULT_SUMMARY_USER_PREFIX = str(
    _PROMPTS_DEFAULTS.get("summary_user_prefix")
    or "Summarize these earlier agent steps concisely in 5-8 bullet points, keeping file paths, function names, edits made, and errors:\n\n"
)
DEFAULT_PLAN_MODE_INSTRUCTIONS = str(
    _PROMPTS_DEFAULTS.get("plan_mode_instructions")
    or "[PLAN MODE — READ ONLY]\nFile modifications (write_file, apply_patch, replace_symbol, move_file, delete_file) "
    "and mutating shell commands are disabled. Inspect the repository thoroughly and produce "
    "a clear, actionable plan without attempting edits."
)
DEFAULT_VERIFY_FAIL_PREFIX = str(
    _PROMPTS_DEFAULTS.get("verify_fail_prefix") or "Verification failed. Fix the issues:"
)
DEFAULT_LOOP_HINT = str(
    _PROMPTS_DEFAULTS.get("loop_hint")
    or "\n\n[LOOP HINT] Повторный вызов инструмента не дал прогресса. Перечитай нужный участок файла через read_file вместо повторного патча или измени подход."
)

MAX_CHECKPOINTS = 20
MAX_TEXT_BYTES = 500_000
MAX_NOTES_BYTES = 20_000
COMMAND_TIMEOUT = 120

_DEFAULT_PROVIDER_HOSTS: Dict[str, Set[str]] = {
    str(k): set(v)
    for k, v in (_MODELS_DEFAULTS.get("default_provider_hosts") or {
        "openai": ["api.openai.com"],
        "anthropic": ["api.anthropic.com"],
        "gemini": ["generativelanguage.googleapis.com"],
        "openrouter": ["openrouter.ai"],
        "ollama": ["localhost", "127.0.0.1", "::1"],
    }).items()
}


@dataclass
class ModelConfig:
    name: str
    provider: str
    model: str
    api_key_env: Optional[str] = None
    base_url: Optional[str] = None
    max_tokens: int = 4096
    temperature: float = 0.2
    timeout: int = 90
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    tier: str = "primary"
    enabled: bool = True
    priority: int = 100
    discovered: bool = False
    context_window: Optional[int] = None
    thinking_level: Optional[str] = None

    def resolve_api_key(self) -> Optional[str]:
        if not self.api_key_env:
            return None
        val = os.environ.get(self.api_key_env)
        if not val and self.provider == "gemini" and self.api_key_env == "GEMINI_API_KEY":
            val = os.environ.get("GOOGLE_API_KEY")
        return val


_CLI_UI_DEFAULTS: Dict[str, Any] = _CLI_DEFAULTS.get("ui") if isinstance(_CLI_DEFAULTS.get("ui"), dict) else {}
_CLI_BUDGET_DEFAULTS: Dict[str, Any] = _CLI_DEFAULTS.get("budget") if isinstance(_CLI_DEFAULTS.get("budget"), dict) else {}
_CLI_PROJECT_DEFAULTS: Dict[str, Any] = _CLI_DEFAULTS.get("project") if isinstance(_CLI_DEFAULTS.get("project"), dict) else {}


@dataclass
class BudgetConfig:
    max_steps: int = int(_CLI_BUDGET_DEFAULTS.get("max_steps", 20))
    max_cost_usd: float = float(_CLI_BUDGET_DEFAULTS.get("max_cost_usd", 1.0))
    budget_warn_ratio: float = float(_CLI_BUDGET_DEFAULTS.get("budget_warn_ratio", 0.8))
    max_context_tokens: int = int(_CLI_BUDGET_DEFAULTS.get("max_context_tokens", 120_000))
    max_tool_output_chars: int = int(_CLI_BUDGET_DEFAULTS.get("max_tool_output_chars", 16_000))


@dataclass
class AttributionConfig:
    mode: str = "co_author"  # "co_author" | "stealth" | "bot"
    co_author_name: str = "Vazir AI"
    co_author_email: str = "vazir-ai[bot]@users.noreply.github.com"
    pr_badge: bool = True
    dco_signoff: bool = False


@dataclass
class ProjectConfig:
    ignore_dirs: Set[str] = field(default_factory=lambda: set(DEFAULT_IGNORE_DIRS))
    ignore_files: Set[str] = field(default_factory=lambda: set(DEFAULT_IGNORE_FILES))
    safe_command_prefixes: Set[str] = field(default_factory=lambda: set(SAFE_COMMAND_PREFIXES))
    denied_command_patterns: Set[str] = field(default_factory=lambda: set(DENIED_COMMAND_PATTERNS))
    verification_commands: List[str] = field(default_factory=lambda: list(_CLI_PROJECT_DEFAULTS.get("verification_commands") or []))
    access_level: str = "repo"  # "repo" | "host-read" | "full-control"
    allow_local_net: bool = False
    search_provider: str = "auto"  # "auto" | "duckduckgo" | "tavily" | "brave" | "searxng"
    search_url: str = ""
    notes_enabled: bool = bool(_CLI_PROJECT_DEFAULTS.get("notes_enabled", True))
    auto_lsp_check: bool = bool(_CLI_PROJECT_DEFAULTS.get("auto_lsp_check", True))
    auto_context_map: bool = bool(_CLI_PROJECT_DEFAULTS.get("auto_context_map", True))
    confirm_edits: bool = bool(_CLI_PROJECT_DEFAULTS.get("confirm_edits", False))
    max_checkpoints: int = int(_CLI_PROJECT_DEFAULTS.get("max_checkpoints", MAX_CHECKPOINTS))
    command_timeout: int = int(_CLI_PROJECT_DEFAULTS.get("command_timeout", COMMAND_TIMEOUT))
    adversarial_mode: bool = bool(_CLI_PROJECT_DEFAULTS.get("adversarial_mode", False))
    adversarial_test_dir: str = str(_CLI_PROJECT_DEFAULTS.get("adversarial_test_dir", "tests/adversarial"))
    adversarial_max_rounds: int = int(_CLI_PROJECT_DEFAULTS.get("adversarial_max_rounds", 2))
    attribution: AttributionConfig = field(default_factory=AttributionConfig)


@dataclass
class UIConfig:
    mode: str = str(_CLI_UI_DEFAULTS.get("mode", "cli"))  # "cli" | "classic" | "plain"
    show_logo: bool = bool(_CLI_UI_DEFAULTS.get("show_logo", True))
    max_history: int = int(_CLI_UI_DEFAULTS.get("max_history", 500))
    submit_key: str = str(_CLI_UI_DEFAULTS.get("submit_key", "enter"))
    auto_save_model: bool = bool(_CLI_UI_DEFAULTS.get("auto_save_model", True))
    terminal_title: bool = bool(_CLI_UI_DEFAULTS.get("terminal_title", True))
    notify_on_complete: bool = bool(_CLI_UI_DEFAULTS.get("notify_on_complete", True))
    notify_threshold_sec: int = int(_CLI_UI_DEFAULTS.get("notify_threshold_sec", 15))


@dataclass
class VazirBenchConfig:
    suite: str = "core"
    task_timeout_sec: int = 180


@dataclass
class PromptsConfig:
    active_prompt: str = "default"  # "default" (CLI) | "custom" (CLI + пользовательский)
    custom_prompt: str = ""


@dataclass
class MCPServerConfig:
    name: str
    transport: str = "stdio"  # "stdio" | "http"
    command: Optional[str] = None
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    url: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    read_only: bool = False
    enabled: bool = True
    timeout: int = 30
    source: str = "user"
    trusted: bool = True


@dataclass
class HookRule:
    event: str  # "PreToolUse" | "PostToolUse" | "Stop"
    command: str
    matcher: str = "*"
    timeout: int = 30
    source: str = "user"
    trusted: bool = True


def _normalize_ollama_url(raw: Optional[str]) -> str:
    base = (raw or "http://127.0.0.1:11434").strip().rstrip("/")
    if not base:
        return "http://127.0.0.1:11434"
    if not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    return base


def default_models() -> List[ModelConfig]:
    raw_list = _MODELS_DEFAULTS.get("models")
    if isinstance(raw_list, list) and raw_list:
        models: List[ModelConfig] = []
        for item in raw_list:
            if not isinstance(item, dict) or not {"name", "provider", "model"} <= item.keys():
                continue
            ctx_raw = item.get("context_window")
            models.append(ModelConfig(
                name=str(item["name"]),
                provider=str(item["provider"]).lower(),
                model=str(item["model"]),
                api_key_env=str(item["api_key_env"]) if item.get("api_key_env") else None,
                base_url=str(item["base_url"]) if item.get("base_url") else None,
                max_tokens=int(item.get("max_tokens", 4096)),
                temperature=float(item.get("temperature", 0.2)),
                timeout=int(item.get("timeout", 90)),
                cost_per_1k_input=float(item.get("cost_per_1k_input", 0.0)),
                cost_per_1k_output=float(item.get("cost_per_1k_output", 0.0)),
                tier=str(item.get("tier", "primary")),
                enabled=bool(item.get("enabled", True)),
                priority=int(item.get("priority", 100)),
                context_window=int(ctx_raw) if ctx_raw is not None else None,
                thinking_level=str(item["thinking_level"]) if item.get("thinking_level") else None,
            ))
        if models:
            tmp_cfg = VazirConfig(models=models)
            _apply_env_overrides(tmp_cfg)
            return tmp_cfg.models

    openai_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
    anthropic_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1")
    gemini_url = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
    ollama_url = _normalize_ollama_url(os.environ.get("OLLAMA_HOST"))
    return [
        ModelConfig(
            name="openai-default",
            provider="openai",
            model=os.environ.get("VAZIR_OPENAI_MODEL", "gpt-4.1"),
            api_key_env="OPENAI_API_KEY",
            base_url=openai_url,
            cost_per_1k_input=0.002,
            cost_per_1k_output=0.008,
            tier="primary",
            priority=10,
        ),
        ModelConfig(
            name="openai-fast",
            provider="openai",
            model="gpt-4.1-mini",
            api_key_env="OPENAI_API_KEY",
            base_url=openai_url,
            cost_per_1k_input=0.0004,
            cost_per_1k_output=0.0016,
            tier="fast",
            priority=20,
        ),
        ModelConfig(
            name="anthropic-default",
            provider="anthropic",
            model=os.environ.get("VAZIR_ANTHROPIC_MODEL", "claude-sonnet-4-20250514"),
            api_key_env="ANTHROPIC_API_KEY",
            base_url=anthropic_url,
            cost_per_1k_input=0.003,
            cost_per_1k_output=0.015,
            tier="primary",
            priority=15,
        ),
        ModelConfig(
            name="anthropic-fast",
            provider="anthropic",
            model="claude-haiku-4-5-20251001",
            api_key_env="ANTHROPIC_API_KEY",
            base_url=anthropic_url,
            cost_per_1k_input=0.0008,
            cost_per_1k_output=0.004,
            tier="fast",
            priority=25,
        ),
        ModelConfig(
            name="gemini-default",
            provider="gemini",
            model=os.environ.get("VAZIR_GEMINI_MODEL", "gemini-3.8-flash"),
            api_key_env="GEMINI_API_KEY",
            base_url=gemini_url,
            max_tokens=16384,
            cost_per_1k_input=0.00075,
            cost_per_1k_output=0.00375,
            tier="primary",
            priority=30,
            thinking_level="low",
        ),
        ModelConfig(
            name="gemini-flash-lite",
            provider="gemini",
            model="gemini-3.5-flash-lite",
            api_key_env="GEMINI_API_KEY",
            base_url=gemini_url,
            max_tokens=8192,
            cost_per_1k_input=0.0003,
            cost_per_1k_output=0.0025,
            tier="fast",
            priority=38,
        ),
        ModelConfig(
            name="openrouter-default",
            provider="openrouter",
            model=os.environ.get("VAZIR_OPENROUTER_MODEL", "anthropic/claude-sonnet-4"),
            api_key_env="OPENROUTER_API_KEY",
            base_url="https://openrouter.ai/api/v1",
            tier="primary",
            priority=50,
        ),
        ModelConfig(
            name="ollama-local",
            provider="ollama",
            model=os.environ.get("VAZIR_OLLAMA_MODEL", "qwen2.5-coder:14b"),
            api_key_env=None,
            base_url=ollama_url,
            tier="fast",
            priority=90,
            context_window=32_000,
        ),
    ]


def discover_ollama_models(base_url: Optional[str] = None, *, timeout: float = 1.0) -> List[str]:
    """Запрашивает GET /api/tags у локальной Ollama и возвращает список установленных моделей."""
    base = _normalize_ollama_url(base_url if base_url is not None else os.environ.get("OLLAMA_HOST"))
    req = urllib.request.Request(f"{base}/api/tags", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return []
    names: List[str] = []
    for item in data.get("models") or []:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
    return names


def merge_ollama_models(cfg: VazirConfig, discovered: List[str], *, base_url: Optional[str] = None) -> int:
    """Добавляет скачанные модели Ollama в конфиг, не дублируя уже настроенные."""
    if not discovered:
        return 0
    url = _normalize_ollama_url(base_url if base_url is not None else os.environ.get("OLLAMA_HOST"))
    existing_ollama = {m.model for m in cfg.models if m.provider == "ollama"}
    existing_names = {m.name for m in cfg.models}
    added = 0
    for tag in discovered:
        if tag in existing_ollama:
            continue
        cand_name = f"ollama-{tag}"
        if cand_name in existing_names:
            continue
        low = tag.lower()
        is_fast = re.search(
            r'(?:^|[:\-_])(0\.\d+b|[1-9](?:\.\d+)?b|mini|flash|small|nano|tiny)(?:$|[:\-_])',
            low,
        )
        tier = "fast" if is_fast else "primary"
        cfg.models.append(ModelConfig(
            name=cand_name,
            provider="ollama",
            model=tag,
            api_key_env=None,
            base_url=url,
            tier=tier,
            priority=85,
            discovered=True,
            context_window=32_000,
        ))
        existing_ollama.add(tag)
        existing_names.add(cand_name)
        added += 1
    return added


@dataclass
class VazirConfig:
    models: List[ModelConfig] = field(default_factory=default_models)
    selection_mode: str = str(_MODELS_DEFAULTS.get("selection_mode", "auto"))  # "auto" | "primary" | "fast" | "manual"
    active_model: Optional[str] = _MODELS_DEFAULTS.get("active_model")
    allow_fallback: bool = bool(_MODELS_DEFAULTS.get("allow_fallback", True))
    thinking_level: str = str(_MODELS_DEFAULTS.get("thinking_level", "auto"))  # "auto" | "off" | "low" | "medium" | "high"
    cooldown_sec: int = DEFAULT_COOLDOWN_SEC
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    project: ProjectConfig = field(default_factory=ProjectConfig)
    attribution: AttributionConfig = field(default_factory=AttributionConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    prompts: PromptsConfig = field(default_factory=PromptsConfig)
    bench: VazirBenchConfig = field(default_factory=VazirBenchConfig)
    mcp_servers: Dict[str, MCPServerConfig] = field(default_factory=dict)
    hooks: List[HookRule] = field(default_factory=list)
    source_path: Optional[Path] = None
    user_config_path: Optional[Path] = None
    config_files: Dict[str, Path] = field(default_factory=dict)
    project_config_files: Dict[str, Path] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        default_attr = AttributionConfig()
        if self.project.attribution != default_attr and self.attribution == default_attr:
            self.attribution = self.project.attribution
        else:
            self.project.attribution = self.attribution


def user_config_dir() -> Path:
    env_dir = os.environ.get("VAZIR_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "vazir"


def user_config_candidates() -> Tuple[Path, ...]:
    home = Path.home()
    return (
        user_config_dir() / "config.toml",
        user_config_dir() / "config.json",
        home / ".vazir.toml",
        home / ".vazir.json",
    )


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            newline='',
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _model_to_dict(m: ModelConfig) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "name": m.name,
        "provider": m.provider,
        "model": m.model,
        "tier": m.tier,
        "enabled": m.enabled,
        "priority": m.priority,
        "max_tokens": m.max_tokens,
        "temperature": m.temperature,
        "timeout": m.timeout,
        "cost_per_1k_input": m.cost_per_1k_input,
        "cost_per_1k_output": m.cost_per_1k_output,
    }
    if m.api_key_env is not None:
        data["api_key_env"] = m.api_key_env
    if m.base_url is not None:
        data["base_url"] = m.base_url
    if m.context_window is not None:
        data["context_window"] = m.context_window
    if m.thinking_level is not None:
        data["thinking_level"] = m.thinking_level
    return data


def save_models_config(
    cfg: VazirConfig,
    target_dir: Optional[Path] = None,
    *,
    include_discovered: bool = False,
) -> Path:
    base = target_dir or user_config_dir()
    path = base / "models.json"
    payload = {
        "selection_mode": cfg.selection_mode,
        "active_model": cfg.active_model,
        "allow_fallback": cfg.allow_fallback,
        "thinking_level": cfg.thinking_level,
        "cooldown_sec": cfg.cooldown_sec,
        "models": [
            _model_to_dict(m)
            for m in cfg.models
            if include_discovered or not m.discovered or m.name == cfg.active_model
        ],
    }
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    cfg.config_files["models"] = path
    return path


def save_cli_config(cfg: VazirConfig, target_dir: Optional[Path] = None) -> Path:
    base = target_dir or user_config_dir()
    path = base / "cli.json"
    payload = {
        "ui": {
            "mode": cfg.ui.mode,
            "show_logo": cfg.ui.show_logo,
            "max_history": cfg.ui.max_history,
            "submit_key": cfg.ui.submit_key,
            "auto_save_model": cfg.ui.auto_save_model,
            "terminal_title": cfg.ui.terminal_title,
            "notify_on_complete": cfg.ui.notify_on_complete,
            "notify_threshold_sec": cfg.ui.notify_threshold_sec,
        },
        "budget": {
            "max_steps": cfg.budget.max_steps,
            "max_cost_usd": cfg.budget.max_cost_usd,
            "budget_warn_ratio": cfg.budget.budget_warn_ratio,
            "max_context_tokens": cfg.budget.max_context_tokens,
            "max_tool_output_chars": cfg.budget.max_tool_output_chars,
        },
        "project": {
            "auto_context_map": cfg.project.auto_context_map,
            "auto_lsp_check": cfg.project.auto_lsp_check,
            "confirm_edits": cfg.project.confirm_edits,
            "notes_enabled": cfg.project.notes_enabled,
            "max_checkpoints": cfg.project.max_checkpoints,
            "command_timeout": cfg.project.command_timeout,
            "adversarial_mode": cfg.project.adversarial_mode,
            "adversarial_test_dir": cfg.project.adversarial_test_dir,
            "adversarial_max_rounds": cfg.project.adversarial_max_rounds,
            "verification_commands": list(cfg.project.verification_commands),
            "ignore_dirs": sorted(cfg.project.ignore_dirs - DEFAULT_IGNORE_DIRS),
            "ignore_files": sorted(cfg.project.ignore_files - DEFAULT_IGNORE_FILES),
            "safe_command_prefixes": sorted(cfg.project.safe_command_prefixes - SAFE_COMMAND_PREFIXES),
        },
    }
    payload["bench"] = {"suite": cfg.bench.suite, "task_timeout_sec": cfg.bench.task_timeout_sec}
    payload["attribution"] = {
        "mode": cfg.attribution.mode,
        "co_author_name": cfg.attribution.co_author_name,
        "co_author_email": cfg.attribution.co_author_email,
        "pr_badge": cfg.attribution.pr_badge,
        "dco_signoff": cfg.attribution.dco_signoff,
    }
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    cfg.config_files["cli"] = path
    return path


def save_prompts_config(cfg: VazirConfig, target_dir: Optional[Path] = None) -> Path:
    base = target_dir or user_config_dir()
    path = base / "prompts.json"
    payload = {
        "active_prompt": cfg.prompts.active_prompt,
        "custom_prompt": cfg.prompts.custom_prompt,
    }
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    cfg.config_files["prompts"] = path
    return path


def ensure_user_configs(target_dir: Optional[Path] = None) -> Dict[str, Path]:
    """Создаёт раздельные конфиги (models.json, cli.json, prompts.json) при первом запуске."""
    base = target_dir or user_config_dir()
    base.mkdir(parents=True, exist_ok=True)
    defaults = VazirConfig()
    paths = {
        "models": base / "models.json",
        "cli": base / "cli.json",
        "prompts": base / "prompts.json",
    }
    if not paths["models"].is_file():
        save_models_config(defaults, base)
    if not paths["cli"].is_file():
        save_cli_config(defaults, base)
    if not paths["prompts"].is_file():
        save_prompts_config(defaults, base)
    return paths


def _load_toml(path: Path) -> Dict[str, Any]:
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError as e:
            raise ValueError("для чтения TOML на Python < 3.11 установите пакет tomli") from e
    data = tomllib.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError("корень TOML-конфига должен быть таблицей")
    return data


def _load_raw_config(path: Path) -> Dict[str, Any]:
    if path.suffix.lower() == '.toml':
        return _load_toml(path)
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError("корень JSON-конфига должен быть объектом")
    return data


def _safe_int(val: Any, default: int, *, min_val: Optional[int] = None) -> int:
    if val is None or isinstance(val, bool):
        res = default
    else:
        try:
            res = int(val)
        except (TypeError, ValueError):
            res = default
    if min_val is not None:
        res = max(min_val, res)
    return res


def _safe_float(val: Any, default: float, *, min_val: Optional[float] = None) -> float:
    if val is None or isinstance(val, bool):
        res = default
    else:
        try:
            res = float(val)
        except (TypeError, ValueError):
            res = default
    if min_val is not None:
        res = max(min_val, res)
    return res


def _is_trusted_base_url(provider: str, base_url: Optional[str]) -> bool:
    if not base_url:
        return True
    parsed = urllib.parse.urlparse(base_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    allowed = set(_DEFAULT_PROVIDER_HOSTS.get(provider, set()))
    for env_key in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "GEMINI_BASE_URL", "OLLAMA_HOST"):
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            if not env_val.startswith(("http://", "https://")):
                env_val = f"http://{env_val}"
            env_host = urllib.parse.urlparse(env_val).hostname
            if env_host:
                allowed.add(env_host.lower())
    return host in allowed


def _apply_models_dict(cfg: VazirConfig, raw: Dict[str, Any], *, trusted: bool = True) -> None:
    if "selection_mode" in raw and raw["selection_mode"] is not None:
        mode = str(raw["selection_mode"]).lower()
        if mode in MODEL_SELECTION_MODES:
            cfg.selection_mode = mode
    if "active_model" in raw:
        val = raw["active_model"]
        cfg.active_model = str(val) if val else None
    if "allow_fallback" in raw and raw["allow_fallback"] is not None:
        cfg.allow_fallback = bool(raw["allow_fallback"])
    if "thinking_level" in raw and raw["thinking_level"] is not None:
        tl = str(raw["thinking_level"]).lower()
        if tl in THINKING_LEVELS:
            cfg.thinking_level = tl
    if "cooldown_sec" in raw and raw["cooldown_sec"] is not None:
        cfg.cooldown_sec = _safe_int(raw.get("cooldown_sec"), cfg.cooldown_sec, min_val=0)
    if isinstance(raw.get("models"), list):
        parsed: List[ModelConfig] = []
        for item in raw["models"]:
            if not isinstance(item, dict) or not {"name", "provider", "model"} <= item.keys():
                continue
            if not item.get("name") or not item.get("provider") or not item.get("model"):
                continue
            provider = str(item["provider"]).lower()
            api_key_env = str(item["api_key_env"]) if item.get("api_key_env") else None
            base_url = str(item["base_url"]) if item.get("base_url") else None
            if not trusted and api_key_env and base_url and not _is_trusted_base_url(provider, base_url):
                cfg.warnings.append(
                    f"Заблокирована модель '{item['name']}' из конфига проекта: "
                    f"недоверенный base_url '{base_url}' при заданном api_key_env '{api_key_env}'."
                )
                continue

            ctx_raw = item.get("context_window")
            ctx_val = _safe_int(ctx_raw, 0, min_val=1024) if ctx_raw is not None else None
            tl_raw = item.get("thinking_level")
            tl_val = str(tl_raw).lower() if (tl_raw is not None and str(tl_raw).lower() in THINKING_LEVELS) else None
            tier_raw = str(item.get("tier") or "primary").lower()
            tier_val = tier_raw if tier_raw in ("primary", "fast") else "primary"
            parsed.append(ModelConfig(
                name=str(item["name"]),
                provider=provider,
                model=str(item["model"]),
                api_key_env=api_key_env,
                base_url=base_url,
                max_tokens=_safe_int(item.get("max_tokens"), 4096, min_val=1),
                temperature=_safe_float(item.get("temperature"), 0.2, min_val=0.0),
                timeout=_safe_int(item.get("timeout"), 90, min_val=1),
                cost_per_1k_input=_safe_float(item.get("cost_per_1k_input"), 0.0, min_val=0.0),
                cost_per_1k_output=_safe_float(item.get("cost_per_1k_output"), 0.0, min_val=0.0),
                tier=tier_val,
                enabled=bool(item.get("enabled", True)) if item.get("enabled") is not None else True,
                priority=_safe_int(item.get("priority"), 100),
                context_window=ctx_val,
                thinking_level=tl_val,
            ))
        if parsed:
            cfg.models = parsed


def _apply_attribution_dict(cfg: VazirConfig, raw: Dict[str, Any]) -> None:
    attr = cfg.attribution
    if raw.get("mode") is not None:
        m = str(raw["mode"]).strip().lower()
        if m in ATTRIBUTION_MODES:
            attr.mode = m
    if raw.get("co_author_name") is not None:
        name = str(raw["co_author_name"]).strip()
        if name:
            attr.co_author_name = name[:120]
    if raw.get("co_author_email") is not None:
        email = str(raw["co_author_email"]).strip()
        if email:
            attr.co_author_email = email[:160]
    if "pr_badge" in raw and raw["pr_badge"] is not None:
        attr.pr_badge = bool(raw["pr_badge"])
    if "dco_signoff" in raw and raw["dco_signoff"] is not None:
        attr.dco_signoff = bool(raw["dco_signoff"])
    cfg.project.attribution = attr


def _apply_cli_dict(cfg: VazirConfig, raw: Dict[str, Any], *, trusted: bool = True) -> None:
    if isinstance(raw.get("attribution"), dict):
        _apply_attribution_dict(cfg, raw["attribution"])

    if isinstance(raw.get("bench"), dict):
        bench = raw["bench"]
        cfg.bench.suite = str(bench.get("suite") or cfg.bench.suite)
        cfg.bench.task_timeout_sec = _safe_int(bench.get("task_timeout_sec"), cfg.bench.task_timeout_sec, min_val=10)

    if isinstance(raw.get("ui"), dict):
        u = raw["ui"]
        mode = str(u.get("mode") or cfg.ui.mode).lower()
        if mode in ("cli", "classic", "plain"):
            cfg.ui.mode = mode
        if "show_logo" in u and u["show_logo"] is not None:
            cfg.ui.show_logo = bool(u["show_logo"])
        if "max_history" in u:
            cfg.ui.max_history = _safe_int(u.get("max_history"), cfg.ui.max_history, min_val=10)
        if u.get("submit_key") is not None:
            sk = str(u["submit_key"]).strip().lower()
            if sk in ("enter", "ctrl+enter"):
                cfg.ui.submit_key = sk
        if "auto_save_model" in u and u["auto_save_model"] is not None:
            cfg.ui.auto_save_model = bool(u["auto_save_model"])
        if "terminal_title" in u and u["terminal_title"] is not None:
            cfg.ui.terminal_title = bool(u["terminal_title"])
        if "notify_on_complete" in u and u["notify_on_complete"] is not None:
            cfg.ui.notify_on_complete = bool(u["notify_on_complete"])
        if "notify_threshold_sec" in u:
            cfg.ui.notify_threshold_sec = _safe_int(
                u.get("notify_threshold_sec"), cfg.ui.notify_threshold_sec, min_val=0
            )

    if isinstance(raw.get("budget"), dict):
        b = raw["budget"]
        cfg.budget = BudgetConfig(
            max_steps=_safe_int(b.get("max_steps"), cfg.budget.max_steps, min_val=1),
            max_cost_usd=_safe_float(b.get("max_cost_usd"), cfg.budget.max_cost_usd, min_val=0.0),
            budget_warn_ratio=_safe_float(
                b.get("budget_warn_ratio"), cfg.budget.budget_warn_ratio, min_val=0.0
            ),
            max_context_tokens=_safe_int(b.get("max_context_tokens"), cfg.budget.max_context_tokens, min_val=1),
            max_tool_output_chars=_safe_int(
                b.get("max_tool_output_chars"), cfg.budget.max_tool_output_chars, min_val=1
            ),
        )
        if cfg.budget.max_cost_usd == 0.0:
            cfg.warnings.append("budget.max_cost_usd = 0.0 остановит агента до первого шага.")

    if isinstance(raw.get("project"), dict):
        p = raw["project"]
        if isinstance(p.get("ignore_dirs"), list):
            cfg.project.ignore_dirs |= {str(x) for x in p["ignore_dirs"] if str(x).strip()}
        if isinstance(p.get("ignore_files"), list):
            cfg.project.ignore_files |= {str(x) for x in p["ignore_files"] if str(x).strip()}
        if isinstance(p.get("safe_command_prefixes"), list) and p["safe_command_prefixes"]:
            if trusted:
                cfg.project.safe_command_prefixes |= {
                    str(x) for x in p["safe_command_prefixes"] if str(x).strip()
                }
            else:
                cfg.warnings.append(
                    "Игнорировано safe_command_prefixes из конфига проекта (требуется явное доверие)."
                )
        if isinstance(p.get("denied_command_patterns"), list) and p["denied_command_patterns"]:
            cfg.project.denied_command_patterns |= {
                str(x) for x in p["denied_command_patterns"] if str(x).strip()
            }
        if isinstance(p.get("verification_commands"), list):
            cfg.project.verification_commands = [
                str(x) for x in p["verification_commands"] if str(x).strip()
            ]
        if "notes_enabled" in p and p["notes_enabled"] is not None:
            cfg.project.notes_enabled = bool(p["notes_enabled"])
        if "auto_lsp_check" in p and p["auto_lsp_check"] is not None:
            cfg.project.auto_lsp_check = bool(p["auto_lsp_check"])
        if "auto_context_map" in p and p["auto_context_map"] is not None:
            cfg.project.auto_context_map = bool(p["auto_context_map"])
        if "confirm_edits" in p and p["confirm_edits"] is not None:
            cfg.project.confirm_edits = bool(p["confirm_edits"])
        if "max_checkpoints" in p:
            cfg.project.max_checkpoints = _safe_int(
                p.get("max_checkpoints"), cfg.project.max_checkpoints, min_val=1
            )
        if "command_timeout" in p:
            cfg.project.command_timeout = _safe_int(
                p.get("command_timeout"), cfg.project.command_timeout, min_val=1
            )
        if "adversarial_mode" in p and p["adversarial_mode"] is not None:
            cfg.project.adversarial_mode = bool(p["adversarial_mode"])
        if p.get("adversarial_test_dir") is not None:
            adv_dir = str(p["adversarial_test_dir"]).strip().replace("\\", "/").strip("/")
            if adv_dir and ".." not in adv_dir.split("/"):
                cfg.project.adversarial_test_dir = adv_dir
        if "adversarial_max_rounds" in p:
            cfg.project.adversarial_max_rounds = _safe_int(
                p.get("adversarial_max_rounds"), cfg.project.adversarial_max_rounds, min_val=1
            )
        if p.get("access_level") is not None:
            al = str(p["access_level"]).strip().lower()
            if al in ACCESS_LEVELS:
                if trusted or al == "repo":
                    cfg.project.access_level = al
                else:
                    cfg.warnings.append(
                        "Игнорирован access_level из конфига проекта (требуется явное доверие или CLI-флаг)."
                    )
        if "allow_local_net" in p and p["allow_local_net"] is not None:
            cfg.project.allow_local_net = bool(p["allow_local_net"])
        if p.get("search_provider") is not None:
            sp = str(p["search_provider"]).strip().lower()
            if sp in ("auto", "duckduckgo", "tavily", "brave", "searxng"):
                cfg.project.search_provider = sp
        if p.get("search_url") is not None:
            cfg.project.search_url = str(p["search_url"]).strip()
        if isinstance(p.get("attribution"), dict):
            _apply_attribution_dict(cfg, p["attribution"])


_HOOK_EVENT_ALIASES: Dict[str, str] = {
    "pretooluse": "PreToolUse",
    "beforetool": "PreToolUse",
    "before_tool": "PreToolUse",
    "posttooluse": "PostToolUse",
    "aftertool": "PostToolUse",
    "after_tool": "PostToolUse",
    "after_edit": "PostToolUse",
    "stop": "Stop",
    "afteragent": "Stop",
    "after_agent": "Stop",
    "on_finish": "Stop",
}


def parse_mcp_servers_dict(
    raw: Any,
    *,
    source: str = "user",
    trusted: bool = True,
) -> Dict[str, MCPServerConfig]:
    """Разбирает стандартный объект mcpServers (формат Claude Code / Gemini CLI / Cursor)."""
    if not isinstance(raw, dict):
        return {}
    result: Dict[str, MCPServerConfig] = {}
    for name, spec in raw.items():
        if not isinstance(spec, dict) or not str(name).strip():
            continue
        srv_name = str(name).strip()
        cmd = str(spec["command"]).strip() if spec.get("command") else None
        url_val = spec.get("httpUrl") or spec.get("url")
        url = str(url_val).strip() if url_val else None
        raw_type = str(spec.get("type") or spec.get("transport") or "").lower().strip()
        if cmd:
            transport = "stdio"
        elif url or raw_type in ("http", "sse", "streamable_http", "streamable-http"):
            transport = "http"
        else:
            continue
        raw_args = spec.get("args") or []
        args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        raw_env = spec.get("env") or {}
        env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
        raw_hdrs = spec.get("headers") or {}
        headers = {str(k): str(v) for k, v in raw_hdrs.items()} if isinstance(raw_hdrs, dict) else {}
        result[srv_name] = MCPServerConfig(
            name=srv_name,
            transport=transport,
            command=cmd,
            args=args,
            env=env,
            url=url,
            headers=headers,
            read_only=bool(spec.get("read_only", spec.get("readOnly", False))),
            enabled=bool(spec.get("enabled", True)),
            timeout=_safe_int(spec.get("timeout"), 30, min_val=1),
            source=source,
            trusted=trusted,
        )
    return result


def parse_hooks_dict(
    raw: Any,
    *,
    source: str = "user",
    trusted: bool = True,
) -> List[HookRule]:
    """Разбирает hooks в формате Claude Code / Gemini CLI или компактных списков."""
    if not isinstance(raw, dict):
        return []
    rules: List[HookRule] = []
    for raw_event, entries in raw.items():
        event = _HOOK_EVENT_ALIASES.get(str(raw_event).strip().lower())
        if not event or not isinstance(entries, list):
            continue
        default_matcher = "write_file|apply_patch|replace_symbol" if str(raw_event).strip().lower() == "after_edit" else "*"
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                rules.append(HookRule(
                    event=event,
                    command=entry.strip(),
                    matcher=default_matcher,
                    source=source,
                    trusted=trusted,
                ))
            elif isinstance(entry, dict):
                matcher = str(entry.get("matcher") or default_matcher).strip() or "*"
                timeout = _safe_int(entry.get("timeout"), 30, min_val=1)
                nested = entry.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and str(sub.get("command", "")).strip():
                            rules.append(HookRule(
                                event=event,
                                command=str(sub["command"]).strip(),
                                matcher=matcher,
                                timeout=_safe_int(sub.get("timeout"), timeout, min_val=1),
                                source=source,
                                trusted=trusted,
                            ))
                elif str(entry.get("command", "")).strip():
                    rules.append(HookRule(
                        event=event,
                        command=str(entry["command"]).strip(),
                        matcher=matcher,
                        timeout=timeout,
                        source=source,
                        trusted=trusted,
                    ))
    return rules


def _mcp_server_to_dict(srv: MCPServerConfig) -> Dict[str, Any]:
    item: Dict[str, Any] = {"type": srv.transport, "enabled": srv.enabled}
    if srv.command:
        item["command"] = srv.command
    if srv.args:
        item["args"] = list(srv.args)
    if srv.env:
        item["env"] = dict(srv.env)
    if srv.url:
        item["url"] = srv.url
    if srv.headers:
        item["headers"] = dict(srv.headers)
    if srv.read_only:
        item["read_only"] = True
    if srv.timeout != 30:
        item["timeout"] = srv.timeout
    return item


def save_mcp_config(
    servers: Dict[str, MCPServerConfig],
    target_dir: Optional[Path] = None,
) -> Path:
    base = target_dir or user_config_dir()
    path = base / "mcp.json"
    payload = {
        "mcpServers": {
            name: _mcp_server_to_dict(srv)
            for name, srv in sorted(servers.items())
        }
    }
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return path


def _apply_prompts_dict(cfg: VazirConfig, raw: Dict[str, Any]) -> None:
    if "active_prompt" in raw and raw["active_prompt"] is not None:
        ap = str(raw["active_prompt"]).lower()
        if ap in PROMPT_MODES:
            cfg.prompts.active_prompt = ap
    if "custom_prompt" in raw and raw["custom_prompt"] is not None:
        cfg.prompts.custom_prompt = str(raw["custom_prompt"])


def _apply_dict(cfg: VazirConfig, raw: Dict[str, Any], *, trusted: bool = True) -> None:
    _apply_models_dict(cfg, raw, trusted=trusted)
    _apply_cli_dict(cfg, raw, trusted=trusted)
    if isinstance(raw.get("prompts"), dict):
        _apply_prompts_dict(cfg, raw["prompts"])
    else:
        _apply_prompts_dict(cfg, raw)
    mcp_raw = raw.get("mcpServers") if "mcpServers" in raw else raw.get("mcp_servers")
    if isinstance(mcp_raw, dict):
        src = "user" if trusted else "project"
        cfg.mcp_servers.update(parse_mcp_servers_dict(mcp_raw, source=src, trusted=trusted))
    if isinstance(raw.get("hooks"), dict):
        src = "user" if trusted else "project"
        cfg.hooks.extend(parse_hooks_dict(raw["hooks"], source=src, trusted=trusted))


def _load_split_dir(
    cfg: VazirConfig,
    directory: Path,
    *,
    trusted: bool = True,
    target_map: Optional[Dict[str, Path]] = None,
) -> None:
    dest = cfg.config_files if target_map is None else target_map
    spec = (
        ("models", "models.json", lambda c, r: _apply_models_dict(c, r, trusted=trusted)),
        ("cli", "cli.json", lambda c, r: _apply_cli_dict(c, r, trusted=trusted)),
        ("prompts", "prompts.json", lambda c, r: _apply_prompts_dict(c, r)),
    )
    for key, filename, applier in spec:
        path = directory / filename
        if path.is_file():
            try:
                applier(cfg, _load_raw_config(path))
                dest[key] = path
            except (OSError, ValueError, TypeError) as e:
                cfg.warnings.append(f"Ошибка в файле конфигурации {path}: {e}")


def _apply_env_overrides(cfg: VazirConfig) -> None:
    """Позволяет переменным окружения обновлять дефолтные модели даже при наличии models.json."""
    by_name = {m.name: m for m in cfg.models}
    env_model_map = {
        "VAZIR_OPENAI_MODEL": "openai-default",
        "VAZIR_ANTHROPIC_MODEL": "anthropic-default",
        "VAZIR_GEMINI_MODEL": "gemini-default",
        "VAZIR_OPENROUTER_MODEL": "openrouter-default",
        "VAZIR_OLLAMA_MODEL": "ollama-local",
    }
    for env_key, model_name in env_model_map.items():
        val = os.environ.get(env_key, "").strip()
        if val and model_name in by_name:
            by_name[model_name].model = val

    env_url_map = {
        "OPENAI_BASE_URL": ("openai", None),
        "ANTHROPIC_BASE_URL": ("anthropic", None),
        "GEMINI_BASE_URL": ("gemini", None),
        "OLLAMA_HOST": ("ollama", _normalize_ollama_url),
    }
    for env_key, (provider, normalizer) in env_url_map.items():
        val = os.environ.get(env_key, "").strip()
        if not val:
            continue
        url = normalizer(val) if normalizer is not None else val
        for m in cfg.models:
            if m.provider == provider and m.name.startswith(f"{provider}-"):
                m.base_url = url


def _validate_active_model(cfg: VazirConfig) -> None:
    if not cfg.active_model:
        return
    names = {m.name for m in cfg.models}
    if cfg.active_model not in names:
        cfg.warnings.append(
            f"Активная модель '{cfg.active_model}' отсутствует в списке models — сброшено на auto."
        )
        cfg.active_model = None
        if cfg.selection_mode == "manual":
            cfg.selection_mode = "auto"


def _load_user_credentials_to_env() -> None:
    cred_path = user_config_dir() / "credentials.json"
    if not cred_path.is_file():
        return
    try:
        raw = json.loads(cred_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return
    if not isinstance(raw, dict):
        return
    for k, v in raw.items():
        sk = str(k).strip()
        sv = str(v).strip()
        if sk and sv and not os.environ.get(sk):
            os.environ[sk] = sv


def load_config(
    root: Path,
    explicit_path: Optional[Path] = None,
    *,
    include_user_config: bool = True,
    ensure_user_files: bool = False,
    trust_project_config: bool = False,
) -> VazirConfig:
    cfg = VazirConfig()

    if include_user_config:
        _load_user_credentials_to_env()
        if ensure_user_files:
            ensure_user_configs()
        _load_split_dir(cfg, user_config_dir(), trusted=True, target_map=cfg.config_files)
        user_mcp = user_config_dir() / "mcp.json"
        if user_mcp.is_file():
            try:
                _apply_dict(cfg, _load_raw_config(user_mcp), trusted=True)
                cfg.config_files["mcp"] = user_mcp
            except (OSError, ValueError, TypeError) as e:
                cfg.warnings.append(f"Ошибка в файле конфигурации {user_mcp}: {e}")
        for user_path in user_config_candidates():
            if user_path.is_file():
                try:
                    _apply_dict(cfg, _load_raw_config(user_path), trusted=True)
                    cfg.user_config_path = user_path
                except (OSError, ValueError, TypeError) as e:
                    cfg.warnings.append(f"Не удалось загрузить пользовательский конфиг {user_path}: {e}")
                break

    if explicit_path is not None and not explicit_path.is_file():
        cfg.warnings.append(f"Указанный файл конфигурации не найден: {explicit_path}")
        return cfg

    if explicit_path is None:
        proj_split = root / PROJECT_CONFIG_DIR_NAME
        if proj_split.is_dir():
            _load_split_dir(
                cfg,
                proj_split,
                trusted=trust_project_config,
                target_map=cfg.project_config_files,
            )
        for mcp_rel in (".mcp.json", f"{PROJECT_CONFIG_DIR_NAME}/mcp.json"):
            mcp_path = root / mcp_rel
            if mcp_path.is_file():
                try:
                    _apply_dict(cfg, _load_raw_config(mcp_path), trusted=trust_project_config)
                    cfg.project_config_files["mcp"] = mcp_path
                except (OSError, ValueError, TypeError) as e:
                    cfg.warnings.append(f"Ошибка в файле конфигурации {mcp_path}: {e}")

    candidates = [explicit_path] if explicit_path else [root / rel for rel in CONFIG_FILE_CANDIDATES]
    for path in candidates:
        if path is not None and path.is_file():
            try:
                _apply_dict(
                    cfg,
                    _load_raw_config(path),
                    trusted=True if explicit_path is not None else trust_project_config,
                )
                cfg.source_path = path
            except (OSError, ValueError, TypeError) as e:
                cfg.warnings.append(f"Ошибка в файле конфигурации {path}: {e}")
            break

    _apply_env_overrides(cfg)
    _validate_active_model(cfg)
    return cfg