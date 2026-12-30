"""Конфигурация моделей, лимитов бюджета, правил проекта и базовых констант."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_IGNORE_DIRS: Set[str] = {
    '.git', '.svn', '.hg', '__pycache__', 'node_modules', 'build', 'dist',
    'venv', '.venv', 'env', '.idea', '.vscode', 'obj', 'bin', '.dart_tool',
    '.gradle', 'gradle', 'target', 'vendor', 'Pods', '.next', '.nuxt',
    'coverage', '.pytest_cache', '.mypy_cache', '.ai_backups', '.ai',
    'AppData', 'Application Data', 'Local Settings', 'Cookies',
    'NetHood', 'PrintHood', 'Recent', 'SendTo', 'Templates', 'Start Menu',
}

DEFAULT_IGNORE_FILES: Set[str] = {
    'package-lock.json', 'yarn.lock', 'pnpm-lock.yaml', 'composer.lock',
    'Cargo.lock', 'poetry.lock', 'Gemfile.lock', 'pubspec.lock',
}

SECRET_FILES_PATTERNS: Set[str] = {
    '.env', '.env.local', '.env.production', 'id_rsa', 'id_ed25519',
    'id_dsa', 'id_ecdsa', 'serviceaccountkey.json', 'credentials.json',
    '.npmrc', '.pypirc', '.netrc',
}
SECRET_EXTENSIONS: Set[str] = {'.pem', '.key', '.p12', '.pfx', '.keystore', '.jks'}

CODE_EXTENSIONS: Set[str] = {
    '.dart', '.py', '.js', '.jsx', '.ts', '.tsx', '.vue', '.svelte',
    '.html', '.css', '.scss', '.go', '.rs', '.java', '.kt', '.kts',
    '.scala', '.groovy', '.gradle', '.c', '.cpp', '.h', '.hpp', '.cc',
    '.cs', '.swift', '.php', '.rb', '.json', '.yaml', '.yml', '.toml',
    '.xml', '.sql', '.md', '.proto', '.asm', '.s', '.ld', '.glsl', '.vert',
    '.frag', '.sh', '.bat', '.ps1',
}

SAFE_COMMAND_PREFIXES: Set[str] = {
    'make', 'ninja', 'cmake', 'pytest', 'python -m unittest', 'npm test',
    'npm run', 'cargo test', 'cargo check', 'cargo build',
    'flutter test', 'flutter analyze', 'flutter build', 'go test', 'go vet',
    'golangci-lint', 'tsc', 'ruff', 'black --check', 'mvn test',
    'gradle test', 'git diff', 'git status',
}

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
MODEL_SELECTION_MODES: Tuple[str, ...] = ("auto", "primary", "fast", "manual")
PROMPT_MODES: Tuple[str, ...] = ("default", "custom")
THINKING_LEVELS: Tuple[str, ...] = ("auto", "off", "low", "medium", "high")
REPO_RULE_FILES: Tuple[str, ...] = ("VAZIR.md", "AGENTS.md")

DEFAULT_CLI_SYSTEM_PROMPT = (
    "You are vazir, an autonomous coding agent operating inside a local repository via CLI/TUI. "
    "Explore first with get_map, find_files, get_skeleton (supports with_deps and returns line ranges), "
    "grep, and read_file; for code analysis, review, or explanation questions without edits, read the relevant "
    "source files before answering and do not run tests unless asked or after making edits; "
    "prefer apply_patch (search/replace, edits array, or start_line/end_line) and move_file for targeted changes; "
    "verify edits via LSP feedback and run_command (tests/linters) before finishing; stay concise."
)

MAX_CHECKPOINTS = 20
MAX_TEXT_BYTES = 500_000
MAX_NOTES_BYTES = 20_000
COMMAND_TIMEOUT = 120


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


@dataclass
class BudgetConfig:
    max_steps: int = 20
    max_cost_usd: float = 1.0
    max_context_tokens: int = 120_000
    max_tool_output_chars: int = 16_000


@dataclass
class ProjectConfig:
    ignore_dirs: Set[str] = field(default_factory=lambda: set(DEFAULT_IGNORE_DIRS))
    ignore_files: Set[str] = field(default_factory=lambda: set(DEFAULT_IGNORE_FILES))
    safe_command_prefixes: Set[str] = field(default_factory=lambda: set(SAFE_COMMAND_PREFIXES))
    verification_commands: List[str] = field(default_factory=list)
    notes_enabled: bool = True
    auto_lsp_check: bool = True
    auto_context_map: bool = True
    confirm_edits: bool = False
    max_checkpoints: int = MAX_CHECKPOINTS
    command_timeout: int = COMMAND_TIMEOUT


@dataclass
class UIConfig:
    mode: str = "cli"  # "cli" | "tui" | "classic" | "plain"
    mouse_enabled: bool = False
    show_logo: bool = True
    max_history: int = 500


@dataclass
class PromptsConfig:
    active_prompt: str = "default"  # "default" (CLI) | "custom" (CLI + пользовательский)
    custom_prompt: str = ""


def default_models() -> List[ModelConfig]:
    openai_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
    anthropic_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1")
    gemini_url = os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta")
    ollama_url = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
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
            max_tokens=8192,
            cost_per_1k_input=0.00075,
            cost_per_1k_output=0.00375,
            tier="primary",
            priority=30,
        ),
        ModelConfig(
            name="gemini-helium",
            provider="gemini",
            model="gemini-helium",
            api_key_env="GEMINI_API_KEY",
            base_url=gemini_url,
            max_tokens=8192,
            cost_per_1k_input=0.0015,
            cost_per_1k_output=0.0075,
            tier="primary",
            priority=32,
        ),
        ModelConfig(
            name="gemini-hydrogen",
            provider="gemini",
            model="gemini-4-hydrogen",
            api_key_env="GEMINI_API_KEY",
            base_url=gemini_url,
            max_tokens=8192,
            cost_per_1k_input=0.0015,
            cost_per_1k_output=0.0075,
            tier="primary",
            priority=34,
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
            name="gemini-lite",
            provider="gemini",
            model="gemini-3.1-flash-lite",
            api_key_env="GEMINI_API_KEY",
            base_url=gemini_url,
            max_tokens=8192,
            cost_per_1k_input=0.00025,
            cost_per_1k_output=0.0015,
            tier="fast",
            priority=40,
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
            name="openrouter-fast",
            provider="openrouter",
            model="google/gemini-2.5-flash",
            api_key_env="OPENROUTER_API_KEY",
            base_url="https://openrouter.ai/api/v1",
            tier="fast",
            priority=55,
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
    base = (base_url or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")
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
    url = (base_url or os.environ.get("OLLAMA_HOST", "http://localhost:11434")).rstrip("/")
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
            r'(?:^|[:\-_])(0\.5b|1b|1\.5b|3b|4b|7b|8b|9b|mini|flash|small|nano|tiny)(?:$|[:\-_])',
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
    selection_mode: str = "auto"  # "auto" | "primary" | "fast" | "manual"
    active_model: Optional[str] = None
    allow_fallback: bool = True
    thinking_level: str = "auto"  # "auto" | "off" | "low" | "medium" | "high"
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    project: ProjectConfig = field(default_factory=ProjectConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    prompts: PromptsConfig = field(default_factory=PromptsConfig)
    source_path: Optional[Path] = None
    user_config_path: Optional[Path] = None
    config_files: Dict[str, Path] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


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


def save_models_config(cfg: VazirConfig, target_dir: Optional[Path] = None) -> Path:
    base = target_dir or user_config_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / "models.json"
    payload = {
        "selection_mode": cfg.selection_mode,
        "active_model": cfg.active_model,
        "allow_fallback": cfg.allow_fallback,
        "thinking_level": cfg.thinking_level,
        "models": [
            _model_to_dict(m)
            for m in cfg.models
            if not m.discovered or m.name == cfg.active_model
        ],
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding='utf-8')
    cfg.config_files["models"] = path
    return path


def save_cli_config(cfg: VazirConfig, target_dir: Optional[Path] = None) -> Path:
    base = target_dir or user_config_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / "cli.json"
    payload = {
        "ui": {
            "mode": cfg.ui.mode,
            "mouse_enabled": cfg.ui.mouse_enabled,
            "show_logo": cfg.ui.show_logo,
            "max_history": cfg.ui.max_history,
        },
        "budget": {
            "max_steps": cfg.budget.max_steps,
            "max_cost_usd": cfg.budget.max_cost_usd,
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
            "verification_commands": list(cfg.project.verification_commands),
            "ignore_dirs": sorted(cfg.project.ignore_dirs - DEFAULT_IGNORE_DIRS),
            "ignore_files": sorted(cfg.project.ignore_files - DEFAULT_IGNORE_FILES),
            "safe_command_prefixes": sorted(cfg.project.safe_command_prefixes - SAFE_COMMAND_PREFIXES),
        },
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding='utf-8')
    cfg.config_files["cli"] = path
    return path


def save_prompts_config(cfg: VazirConfig, target_dir: Optional[Path] = None) -> Path:
    base = target_dir or user_config_dir()
    base.mkdir(parents=True, exist_ok=True)
    path = base / "prompts.json"
    payload = {
        "active_prompt": cfg.prompts.active_prompt,
        "custom_prompt": cfg.prompts.custom_prompt,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding='utf-8')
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
    with open(path, 'rb') as f:
        data = tomllib.load(f)
    if not isinstance(data, dict):
        raise ValueError("корень TOML-конфига должен быть таблицей")
    return data


def _load_raw_config(path: Path) -> Dict[str, Any]:
    if path.suffix.lower() == '.toml':
        return _load_toml(path)
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError("корень JSON-конфига должен быть объектом")
    return data


def _apply_models_dict(cfg: VazirConfig, raw: Dict[str, Any]) -> None:
    if "selection_mode" in raw:
        mode = str(raw["selection_mode"]).lower()
        if mode in MODEL_SELECTION_MODES:
            cfg.selection_mode = mode
    if "active_model" in raw:
        val = raw["active_model"]
        cfg.active_model = str(val) if val else None
    if "allow_fallback" in raw:
        cfg.allow_fallback = bool(raw["allow_fallback"])
    if "thinking_level" in raw:
        tl = str(raw["thinking_level"]).lower()
        if tl in THINKING_LEVELS:
            cfg.thinking_level = tl
    if isinstance(raw.get("models"), list):
        parsed: List[ModelConfig] = []
        for item in raw["models"]:
            if not isinstance(item, dict) or not {"name", "provider", "model"} <= item.keys():
                continue
            ctx_raw = item.get("context_window")
            ctx_val = max(1024, int(ctx_raw)) if ctx_raw is not None else None
            tl_raw = item.get("thinking_level")
            tl_val = str(tl_raw).lower() if (tl_raw is not None and str(tl_raw).lower() in THINKING_LEVELS) else None
            parsed.append(ModelConfig(
                name=str(item["name"]),
                provider=str(item["provider"]).lower(),
                model=str(item["model"]),
                api_key_env=item.get("api_key_env"),
                base_url=item.get("base_url"),
                max_tokens=int(item.get("max_tokens", 4096)),
                temperature=float(item.get("temperature", 0.2)),
                timeout=int(item.get("timeout", 90)),
                cost_per_1k_input=float(item.get("cost_per_1k_input", 0.0)),
                cost_per_1k_output=float(item.get("cost_per_1k_output", 0.0)),
                tier=str(item.get("tier", "primary")).lower(),
                enabled=bool(item.get("enabled", True)),
                priority=int(item.get("priority", 100)),
                context_window=ctx_val,
                thinking_level=tl_val,
            ))
        if parsed:
            cfg.models = parsed


def _apply_cli_dict(cfg: VazirConfig, raw: Dict[str, Any]) -> None:
    if isinstance(raw.get("ui"), dict):
        u = raw["ui"]
        mode = str(u.get("mode", cfg.ui.mode)).lower()
        if mode in ("cli", "tui", "classic", "plain"):
            cfg.ui.mode = mode
        if "mouse_enabled" in u:
            cfg.ui.mouse_enabled = bool(u["mouse_enabled"])
        if "show_logo" in u:
            cfg.ui.show_logo = bool(u["show_logo"])
        if "max_history" in u:
            cfg.ui.max_history = max(10, int(u["max_history"]))

    if isinstance(raw.get("budget"), dict):
        b = raw["budget"]
        cfg.budget = BudgetConfig(
            max_steps=max(1, int(b.get("max_steps", cfg.budget.max_steps))),
            max_cost_usd=max(0.0, float(b.get("max_cost_usd", cfg.budget.max_cost_usd))),
            max_context_tokens=max(1, int(b.get("max_context_tokens", cfg.budget.max_context_tokens))),
            max_tool_output_chars=max(1, int(b.get("max_tool_output_chars", cfg.budget.max_tool_output_chars))),
        )

    if isinstance(raw.get("project"), dict):
        p = raw["project"]
        if isinstance(p.get("ignore_dirs"), list):
            cfg.project.ignore_dirs |= {str(x) for x in p["ignore_dirs"]}
        if isinstance(p.get("ignore_files"), list):
            cfg.project.ignore_files |= {str(x) for x in p["ignore_files"]}
        if isinstance(p.get("safe_command_prefixes"), list):
            cfg.project.safe_command_prefixes |= {str(x) for x in p["safe_command_prefixes"]}
        if isinstance(p.get("verification_commands"), list):
            cfg.project.verification_commands = [str(x) for x in p["verification_commands"]]
        if "notes_enabled" in p:
            cfg.project.notes_enabled = bool(p["notes_enabled"])
        if "auto_lsp_check" in p:
            cfg.project.auto_lsp_check = bool(p["auto_lsp_check"])
        if "auto_context_map" in p:
            cfg.project.auto_context_map = bool(p["auto_context_map"])
        if "confirm_edits" in p:
            cfg.project.confirm_edits = bool(p["confirm_edits"])
        if "max_checkpoints" in p:
            cfg.project.max_checkpoints = max(1, int(p["max_checkpoints"]))
        if "command_timeout" in p:
            cfg.project.command_timeout = max(1, int(p["command_timeout"]))


def _apply_prompts_dict(cfg: VazirConfig, raw: Dict[str, Any]) -> None:
    if "active_prompt" in raw:
        ap = str(raw["active_prompt"]).lower()
        if ap in PROMPT_MODES:
            cfg.prompts.active_prompt = ap
    if "custom_prompt" in raw:
        cfg.prompts.custom_prompt = str(raw["custom_prompt"])


def _apply_dict(cfg: VazirConfig, raw: Dict[str, Any]) -> None:
    _apply_models_dict(cfg, raw)
    _apply_cli_dict(cfg, raw)
    if isinstance(raw.get("prompts"), dict):
        _apply_prompts_dict(cfg, raw["prompts"])
    else:
        _apply_prompts_dict(cfg, raw)


def _load_split_dir(cfg: VazirConfig, directory: Path) -> None:
    spec = (
        ("models", "models.json", _apply_models_dict),
        ("cli", "cli.json", _apply_cli_dict),
        ("prompts", "prompts.json", _apply_prompts_dict),
    )
    for key, filename, applier in spec:
        path = directory / filename
        if path.is_file():
            try:
                applier(cfg, _load_raw_config(path))
                cfg.config_files[key] = path
            except (OSError, ValueError, TypeError) as e:
                cfg.warnings.append(f"Ошибка в файле конфигурации {path}: {e}")


def load_config(
    root: Path,
    explicit_path: Optional[Path] = None,
    *,
    include_user_config: bool = True,
    ensure_user_files: bool = False,
) -> VazirConfig:
    cfg = VazirConfig()

    if include_user_config:
        if ensure_user_files:
            ensure_user_configs()
        _load_split_dir(cfg, user_config_dir())
        for user_path in user_config_candidates():
            if user_path.is_file():
                try:
                    _apply_dict(cfg, _load_raw_config(user_path))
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
            _load_split_dir(cfg, proj_split)

    candidates = [explicit_path] if explicit_path else [root / rel for rel in CONFIG_FILE_CANDIDATES]
    for path in candidates:
        if path is not None and path.is_file():
            try:
                _apply_dict(cfg, _load_raw_config(path))
                cfg.source_path = path
            except (OSError, ValueError, TypeError) as e:
                cfg.warnings.append(f"Ошибка в файле конфигурации {path}: {e}")
            break
    return cfg
