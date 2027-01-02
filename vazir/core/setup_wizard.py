"""Мастер первой настройки vazir, управление API-ключами и обновление списка моделей провайдеров."""

from __future__ import annotations

import getpass
import json
import os
import stat
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from vazir.agent.providers.discovery import discover_cloud_models, merge_discovered_models
from vazir.core.config import (
    MODEL_SELECTION_MODES,
    THINKING_LEVELS,
    VazirConfig,
    _atomic_write_text,
    access_level_label,
    discover_ollama_models,
    load_config,
    merge_ollama_models,
    normalize_access_level,
    save_cli_config,
    save_models_config,
    user_config_dir,
)

try:
    from rich import box
    from rich.panel import Panel
    from rich.table import Table

    _HAS_RICH = True
except ImportError:
    _HAS_RICH = False


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    env_key: Optional[str]
    base_url_env: Optional[str]
    default_url: str
    placeholder: str
    supports_cloud_refresh: bool = False
    portal_url: str = ""


PROVIDER_SPECS: Tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="openai",
        label="OpenAI",
        env_key="OPENAI_API_KEY",
        base_url_env="OPENAI_BASE_URL",
        default_url="https://api.openai.com/v1",
        placeholder="sk-...",
        supports_cloud_refresh=True,
        portal_url="https://platform.openai.com/api-keys",
    ),
    ProviderSpec(
        id="anthropic",
        label="Anthropic (Claude)",
        env_key="ANTHROPIC_API_KEY",
        base_url_env="ANTHROPIC_BASE_URL",
        default_url="https://api.anthropic.com/v1",
        placeholder="sk-ant-...",
        supports_cloud_refresh=False,
        portal_url="https://console.anthropic.com/settings/keys",
    ),
    ProviderSpec(
        id="gemini",
        label="Google Gemini",
        env_key="GEMINI_API_KEY",
        base_url_env="GEMINI_BASE_URL",
        default_url="https://generativelanguage.googleapis.com/v1beta",
        placeholder="AIza...",
        supports_cloud_refresh=True,
        portal_url="https://aistudio.google.com/app/apikey",
    ),
    ProviderSpec(
        id="openrouter",
        label="OpenRouter",
        env_key="OPENROUTER_API_KEY",
        base_url_env=None,
        default_url="https://openrouter.ai/api/v1",
        placeholder="sk-or-...",
        supports_cloud_refresh=True,
        portal_url="https://openrouter.ai/keys",
    ),
    ProviderSpec(
        id="ollama",
        label="Ollama (локально)",
        env_key=None,
        base_url_env="OLLAMA_HOST",
        default_url="http://127.0.0.1:11434",
        placeholder="http://127.0.0.1:11434",
        supports_cloud_refresh=False,
        portal_url="https://ollama.com/download",
    ),
    ProviderSpec(
        id="github",
        label="GitHub Personal Access Token",
        env_key="GITHUB_TOKEN",
        base_url_env=None,
        default_url="https://api.github.com",
        placeholder="ghp_... / github_pat_...",
        supports_cloud_refresh=False,
        portal_url="https://github.com/settings/tokens",
    ),
)

DEFAULT_GITHUB_CLIENT_ID = "Iv23li2JZJLEzkW46DP1"

_CRED_ENV_KEYS = frozenset({
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "OPENAI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "GEMINI_BASE_URL",
    "OLLAMA_HOST",
})


def get_github_client_id() -> str:
    return os.environ.get("VAZIR_GITHUB_CLIENT_ID", "").strip() or DEFAULT_GITHUB_CLIENT_ID


def _github_oauth_post(url: str, payload: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "vazir-cli",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def request_github_device_code(
    client_id: Optional[str] = None,
    *,
    scopes: str = "repo,read:user",
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """Запрашивает у GitHub одноразовый user_code и device_code для авторизации устройства (RFC 8628)."""
    cid = (client_id or get_github_client_id()).strip()
    if not cid:
        return {"ok": False, "error": "Не задан Client ID GitHub App"}
    try:
        data = _github_oauth_post(
            "https://github.com/login/device/code",
            {"client_id": cid, "scope": scopes},
            timeout=timeout,
        )
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"Ошибка запроса кода устройства (HTTP {e.code})"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return {"ok": False, "error": f"Нет соединения с GitHub: {e}"}

    if "device_code" not in data or "user_code" not in data:
        err_msg = data.get("error_description") or data.get("error") or "Не удалось получить код устройства"
        return {"ok": False, "error": err_msg}

    return {
        "ok": True,
        "device_code": data["device_code"],
        "user_code": data["user_code"],
        "verification_uri": data.get("verification_uri", "https://github.com/login/device"),
        "expires_in": data.get("expires_in", 900),
        "interval": max(5, int(data.get("interval", 5))),
    }


def poll_github_device_token(
    device_code: str,
    client_id: Optional[str] = None,
    *,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """Опрашивает GitHub на предмет подтверждения авторизации устройства пользователем."""
    cid = (client_id or get_github_client_id()).strip()
    clean_code = device_code.strip()
    if not clean_code:
        return {"ok": False, "error": "Отсутствует device_code"}
    try:
        data = _github_oauth_post(
            "https://github.com/login/oauth/access_token",
            {
                "client_id": cid,
                "device_code": clean_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            timeout=timeout,
        )
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"Ошибка проверки авторизации (HTTP {e.code})"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return {"ok": False, "error": f"Нет соединения с GitHub: {e}"}

    token = data.get("access_token")
    if token:
        save_user_credentials({"GITHUB_TOKEN": token}, apply_env=True)
        login = ""
        try:
            req_u = urllib.request.Request(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "vazir-cli",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                method="GET",
            )
            with urllib.request.urlopen(req_u, timeout=5.0) as resp_u:
                u_data = json.loads(resp_u.read().decode("utf-8", errors="replace"))
                login = str(u_data.get("login") or "").strip()
        except Exception:
            pass
        return {
            "ok": True,
            "status": "approved",
            "access_token_masked": mask_secret(token),
            "login": login,
            "message": f"GitHub успешно подключён (@{login})" if login else "GitHub успешно подключён",
        }

    err = data.get("error")
    if err == "authorization_pending":
        return {"ok": True, "status": "pending"}
    if err == "slow_down":
        return {"ok": True, "status": "slow_down", "interval": int(data.get("interval", 10))}
    if err == "expired_token":
        return {"ok": False, "status": "expired", "error": "Время действия кода истекло. Повторите вход."}
    if err == "access_denied":
        return {"ok": False, "status": "denied", "error": "Авторизация отклонена."}

    return {"ok": False, "error": data.get("error_description") or err or "Неизвестный ответ авторизации"}


def credentials_path(target_dir: Optional[Path] = None) -> Path:
    return (target_dir or user_config_dir()) / "credentials.json"


def setup_marker_path(target_dir: Optional[Path] = None) -> Path:
    return (target_dir or user_config_dir()) / ".setup_done"


def mask_secret(val: str) -> str:
    s = val.strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return f"{s[:4]}...{s[-4:]}"


def load_user_credentials(target_dir: Optional[Path] = None) -> Dict[str, str]:
    p = credentials_path(target_dir)
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in raw.items():
        sk = str(k).strip()
        sv = str(v).strip()
        if sk in _CRED_ENV_KEYS and sv:
            out[sk] = sv
    return out


def apply_user_credentials_to_env(*, override: bool = False, target_dir: Optional[Path] = None) -> Dict[str, str]:
    creds = load_user_credentials(target_dir)
    for k, v in creds.items():
        if override or not os.environ.get(k):
            os.environ[k] = v
    return creds


def save_user_credentials(
    updates: Dict[str, Optional[str]],
    *,
    apply_env: bool = True,
    target_dir: Optional[Path] = None,
) -> Path:
    p = credentials_path(target_dir)
    cur = load_user_credentials(target_dir)
    for k, v in updates.items():
        if k not in _CRED_ENV_KEYS:
            continue
        if v is None or not str(v).strip():
            cur.pop(k, None)
            if apply_env and k in os.environ:
                os.environ.pop(k, None)
        else:
            val = str(v).strip()
            cur[k] = val
            if apply_env:
                os.environ[k] = val
    _atomic_write_text(p, json.dumps(cur, indent=2, ensure_ascii=False) + "\n")
    if os.name == "posix":
        try:
            os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
    return p


def mark_setup_done(done: bool = True, *, target_dir: Optional[Path] = None) -> Path:
    p = setup_marker_path(target_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    if done:
        _atomic_write_text(p, "1\n")
    else:
        p.unlink(missing_ok=True)
    return p


def clear_all_credentials(*, apply_env: bool = True, target_dir: Optional[Path] = None) -> Path:
    return save_user_credentials({k: None for k in _CRED_ENV_KEYS}, apply_env=apply_env, target_dir=target_dir)


def test_provider_key(
    provider: str,
    *,
    api_key: str = "",
    base_url: str = "",
    timeout: float = 2.5,
) -> Dict[str, Any]:
    """Отправляет микро-запрос проверки авторизации к провайдеру без генерации токенов."""
    prov = provider.strip().lower()
    spec = next((s for s in PROVIDER_SPECS if s.id == prov), None)
    if spec is None:
        return {"ok": False, "provider": prov, "error": f"Неизвестный провайдер: {provider}"}

    eff_key = api_key.strip()
    if not eff_key and spec.env_key:
        eff_key = os.environ.get(spec.env_key, "").strip()
        if not eff_key and prov == "gemini":
            eff_key = os.environ.get("GOOGLE_API_KEY", "").strip()
        elif not eff_key and prov == "github":
            eff_key = os.environ.get("GH_TOKEN", "").strip()

    if spec.env_key and not eff_key:
        return {"ok": False, "provider": prov, "error": "API-ключ не задан"}

    eff_url = (base_url.strip() or (os.environ.get(spec.base_url_env, "").strip() if spec.base_url_env else "") or spec.default_url).rstrip("/")
    if prov == "ollama" and not eff_url.startswith(("http://", "https://")):
        eff_url = f"http://{eff_url}"

    headers: Dict[str, str] = {"Accept": "application/json", "User-Agent": "vazir-cli"}
    if prov in ("openai", "openrouter"):
        url = f"{eff_url}/models"
        headers["Authorization"] = f"Bearer {eff_key}"
    elif prov == "anthropic":
        url = f"{eff_url}/models"
        headers["x-api-key"] = eff_key
        headers["anthropic-version"] = "2023-06-01"
    elif prov == "gemini":
        url = f"{eff_url}/models"
        headers["x-goog-api-key"] = eff_key
    elif prov == "ollama":
        url = f"{eff_url}/api/tags"
    elif prov == "github":
        url = f"{eff_url}/user"
        headers["Authorization"] = f"Bearer {eff_key}"
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    else:
        return {"ok": False, "provider": prov, "error": f"Проверка для {prov} не поддерживается"}

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        if prov in ("openai", "anthropic", "openrouter"):
            count = len(data.get("data") or []) if isinstance(data, dict) else 0
            return {"ok": True, "provider": prov, "models_count": count, "message": "Подключение успешно"}
        if prov in ("gemini", "ollama"):
            count = len(data.get("models") or []) if isinstance(data, dict) else 0
            return {"ok": True, "provider": prov, "models_count": count, "message": "Подключение успешно"}
        if prov == "github":
            login = str((data or {}).get("login") or "").strip() if isinstance(data, dict) else ""
            msg = f"Подключение успешно (@{login})" if login else "Подключение успешно"
            return {"ok": True, "provider": prov, "models_count": 0, "login": login, "message": msg}
        return {"ok": True, "provider": prov, "models_count": 0, "message": "Подключение успешно"}
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return {"ok": False, "provider": prov, "error": f"Неверный API ключ (HTTP {e.code})"}
        return {"ok": False, "provider": prov, "error": f"Ошибка HTTP {e.code} {e.reason}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        reason = getattr(e, "reason", None) or str(e)
        return {"ok": False, "provider": prov, "error": f"Нет соединения: {reason}"}


def provider_key_status(cfg: Optional[VazirConfig] = None, *, target_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    creds = load_user_credentials(target_dir)
    rows: List[Dict[str, Any]] = []
    for spec in PROVIDER_SPECS:
        raw_val = ""
        if spec.env_key:
            raw_val = os.environ.get(spec.env_key, "").strip()
            if not raw_val and spec.id == "gemini":
                raw_val = os.environ.get("GOOGLE_API_KEY", "").strip()
            elif not raw_val and spec.id == "github":
                raw_val = os.environ.get("GH_TOKEN", "").strip()
        base_url = spec.default_url
        if spec.base_url_env and os.environ.get(spec.base_url_env, "").strip():
            base_url = os.environ.get(spec.base_url_env, "").strip()
        elif cfg is not None:
            m_match = next((m for m in cfg.models if m.provider == spec.id and m.base_url), None)
            if m_match and m_match.base_url:
                base_url = m_match.base_url
        rows.append({
            "id": spec.id,
            "label": spec.label,
            "env_key": spec.env_key or "",
            "base_url_env": spec.base_url_env or "",
            "base_url": base_url,
            "default_url": spec.default_url,
            "has_base_url": bool(spec.base_url_env or spec.id in ("openai", "anthropic", "gemini", "ollama")),
            "portal_url": spec.portal_url,
            "placeholder": spec.placeholder,
            "configured": bool(raw_val) if spec.env_key else True,
            "masked": mask_secret(raw_val) if raw_val else "",
            "source": "credentials" if (spec.env_key and spec.env_key in creds) else ("env" if raw_val else ""),
            "supports_refresh": bool(spec.supports_cloud_refresh or spec.id == "ollama"),
        })
    return rows


def is_first_run(cfg: Optional[VazirConfig] = None, *, target_dir: Optional[Path] = None) -> bool:
    if setup_marker_path(target_dir).is_file():
        return False
    if load_user_credentials(target_dir):
        return False
    for spec in PROVIDER_SPECS:
        if spec.id == "github":
            continue
        if spec.env_key and os.environ.get(spec.env_key, "").strip():
            return False
    if os.environ.get("GOOGLE_API_KEY", "").strip():
        return False
    if cfg is not None and any(m.provider == "ollama" and m.discovered for m in cfg.models):
        return False
    return True


def refresh_provider_models(
    cfg: VazirConfig,
    *,
    providers: Optional[List[str]] = None,
    persist: bool = True,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Опрашивает Ollama и облачные API провайдеров, добавляя актуальные модели в cfg."""
    wanted = {p.strip().lower() for p in providers} if providers else {"ollama", "openai", "gemini", "openrouter"}
    added_ollama = 0
    added_cloud = 0
    discovered_ollama: List[str] = []
    by_provider: Dict[str, int] = {}

    if "ollama" in wanted:
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        ollama_url = ollama_cfg.base_url if ollama_cfg else None
        discovered_ollama = discover_ollama_models(ollama_url, timeout=min(timeout, 1.5))
        if discovered_ollama:
            added_ollama = merge_ollama_models(cfg, discovered_ollama, base_url=ollama_url)
            by_provider["ollama"] = len(discovered_ollama)

    for prov in ("openai", "gemini", "openrouter"):
        if prov not in wanted:
            continue
        sample = next((m for m in cfg.models if m.provider == prov and m.resolve_api_key()), None)
        env_name = {"openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY", "openrouter": "OPENROUTER_API_KEY"}[prov]
        key_val = (sample.resolve_api_key() if sample is not None else os.environ.get(env_name, "")) or ""
        if not key_val and prov == "gemini":
            key_val = os.environ.get("GOOGLE_API_KEY", "")
        if not key_val.strip():
            continue
        base_url = sample.base_url if sample is not None else None
        found_ids = discover_cloud_models(prov, key_val, base_url=base_url, timeout=timeout)
        by_provider[prov] = len(found_ids)
        added_cloud += merge_discovered_models(
            cfg,
            prov,
            found_ids,
            api_key_env=(sample.api_key_env if sample is not None else env_name),
            base_url=base_url,
        )

    if persist and (added_ollama or added_cloud):
        save_models_config(cfg, include_discovered=True)

    return {
        "ok": True,
        "added_ollama": added_ollama,
        "added_cloud": added_cloud,
        "added": added_ollama + added_cloud,
        "discovered_ollama": discovered_ollama,
        "by_provider": by_provider,
        "total_models": len(cfg.models),
    }


def _prompt_line(ui: Any, text: str, *, secret: bool = False) -> str:
    if secret and sys.stdin.isatty():
        try:
            return getpass.getpass(text).strip()
        except (EOFError, KeyboardInterrupt):
            raise
        except Exception:
            pass
    if hasattr(ui, "prompt_input"):
        return str(ui.prompt_input(text)).strip()
    return input(text).strip()


def _render_setup_header(ui: Any, rows: List[Dict[str, Any]]) -> None:
    if _HAS_RICH and getattr(ui, "console", None) is not None:
        from vazir.ui import VAZIR_MINI_LOGO

        ui.console.print(
            Panel(
                f"[bold cyan]{VAZIR_MINI_LOGO}[/bold cyan]\n"
                "[bold]Мастер первой настройки vazir[/bold]\n"
                "[dim]Ключи сохраняются локально в credentials.json (права 0600 на POSIX) и не попадают в проекты.[/dim]",
                border_style="cyan",
                box=box.ROUNDED,
                padding=(0, 2),
            )
        )
        tbl = Table(title="Провайдеры LLM", box=box.SIMPLE, border_style="cyan")
        tbl.add_column("Провайдер", style="bold cyan")
        tbl.add_column("Переменная", style="dim")
        tbl.add_column("Статус", style="green")
        for r in rows:
            st_txt = f"✓ задан ({r['masked']})" if (r["env_key"] and r["configured"]) else (r["base_url"] if not r["env_key"] else "— не задан")
            tbl.add_row(r["label"], r["env_key"] or r["base_url_env"], st_txt)
        ui.console.print(tbl)
    else:
        ui.show_info("=== Мастер первой настройки vazir ===")
        for r in rows:
            st_txt = f"задан ({r['masked']})" if (r["env_key"] and r["configured"]) else (r["base_url"] if not r["env_key"] else "не задан")
            ui.show_info(f"  - {r['label']} [{r['env_key'] or r['base_url_env']}]: {st_txt}")


def _offer_benchmark(root: Path, ui: Any, cfg: VazirConfig) -> None:
    if not sys.stdin.isatty():
        return
    from vazir.agent.router import ModelRouter

    router = ModelRouter(cfg.models, active_model=cfg.active_model, selection_mode=cfg.selection_mode)
    if not router.available_models():
        return
    try:
        answer = _prompt_line(ui, "  Проверить модель быстрым бенчмарком (3 задачи)? [y/N]: ").lower()
        if answer not in ("y", "yes", "д", "да"):
            return
        from vazir.bench import BenchmarkRunner
        from vazir.bench.report import format_cli_report, run_with_progress

        report = run_with_progress(BenchmarkRunner(cfg, router, root), "prompt-check", None)
        ui.show_info(format_cli_report(report))
    except (EOFError, KeyboardInterrupt):
        ui.show_warning("\nБенчмарк прерван.")
    except Exception as e:
        ui.show_warning(f"Бенчмарк не выполнен: {e}")


def run_cli_setup_wizard(
    root: Path,
    ui: Any,
    *,
    cfg: Optional[VazirConfig] = None,
    force: bool = False,
) -> Tuple[bool, VazirConfig]:
    """Интерактивный мастер настройки API-ключей, моделей и CLI."""
    eff_cfg = cfg or load_config(root)
    status_rows = provider_key_status(eff_cfg)
    _render_setup_header(ui, status_rows)

    ui.show_info("\n[1/3] API-ключи провайдеров (Enter — оставить без изменений, '-' — очистить):")
    cred_updates: Dict[str, Optional[str]] = {}
    try:
        for spec in PROVIDER_SPECS:
            if spec.id == "github":
                continue
            if spec.env_key:
                cur = next((r for r in status_rows if r["id"] == spec.id), {})
                cur_hint = f" [{cur.get('masked')}]" if cur.get("configured") else ""
                val = _prompt_line(ui, f"  {spec.label} ({spec.env_key}){cur_hint}: ", secret=True)
                if val == "-":
                    cred_updates[spec.env_key] = None
                elif val:
                    cred_updates[spec.env_key] = val
            elif spec.base_url_env:
                cur_url = os.environ.get(spec.base_url_env, "").strip() or spec.default_url
                val = _prompt_line(ui, f"  {spec.label} URL [{cur_url}]: ")
                if val == "-":
                    cred_updates[spec.base_url_env] = None
                elif val:
                    cred_updates[spec.base_url_env] = val
                    for m in eff_cfg.models:
                        if m.provider == "ollama":
                            m.base_url = val

        if cred_updates:
            save_user_credentials(cred_updates, apply_env=True)
            ui.show_info("Ключи сохранены.")

        ui.show_info("\n[2/3] Проверка доступных моделей и выбор роутинга:")
        ref = refresh_provider_models(eff_cfg, persist=True, timeout=3.0)
        if ref["discovered_ollama"]:
            ui.show_info(f"  Ollama: обнаружено моделей — {len(ref['discovered_ollama'])}")
        if ref["added_cloud"]:
            ui.show_info(f"  Облако: добавлено новых моделей — {ref['added_cloud']}")

        mode_in = _prompt_line(
            ui,
            f"  Режим выбора моделей ({'/'.join(MODEL_SELECTION_MODES)}) [{eff_cfg.selection_mode}]: ",
        ).lower()
        if mode_in in MODEL_SELECTION_MODES:
            eff_cfg.selection_mode = mode_in

        think_in = _prompt_line(
            ui,
            f"  Глубина рассуждений ({'/'.join(THINKING_LEVELS)}) [{eff_cfg.thinking_level}]: ",
        ).lower()
        if think_in in THINKING_LEVELS:
            eff_cfg.thinking_level = think_in

        ui.show_info("\n[3/3] Персонализация CLI:")
        sub_in = _prompt_line(
            ui,
            f"  Клавиша отправки сообщений (enter / ctrl+enter) [{eff_cfg.ui.submit_key}]: ",
        ).lower()
        if sub_in in ("enter", "ctrl+enter"):
            eff_cfg.ui.submit_key = sub_in

        cur_acc = access_level_label(eff_cfg.project.access_level).lower()
        acc_in = _prompt_line(
            ui,
            f"  Уровень доступа по умолчанию (workspace / inspect / full) [{cur_acc}]: ",
        ).lower()
        if acc_in:
            norm_acc = normalize_access_level(acc_in)
            if norm_acc:
                eff_cfg.project.access_level = norm_acc

        ce_cur = "y" if eff_cfg.project.confirm_edits else "n"
        ce_in = _prompt_line(ui, f"  Спрашивать подтверждение перед правками файлов? [y/N] ({ce_cur}): ").lower()
        if ce_in in ("y", "yes", "д", "да"):
            eff_cfg.project.confirm_edits = True
        elif ce_in in ("n", "no", "н", "нет"):
            eff_cfg.project.confirm_edits = False

        budget_in = _prompt_line(
            ui,
            f"  Лимит стоимости на сессию USD [{eff_cfg.budget.max_cost_usd}]: ",
        )
        if budget_in:
            try:
                eff_cfg.budget.max_cost_usd = max(0.0, float(budget_in))
            except ValueError:
                ui.show_warning("Некорректная сумма — оставлено предыдущее значение.")

        save_models_config(eff_cfg, include_discovered=True)
        save_cli_config(eff_cfg)
        mark_setup_done(True)
        ui.show_info("\n✓ Настройка завершена! Конфиги сохранены в ~/.config/vazir (можно перезапустить через /setup).")
        _offer_benchmark(root, ui, eff_cfg)
        return True, eff_cfg
    except (EOFError, KeyboardInterrupt):
        if not force:
            mark_setup_done(True)
        ui.show_warning("\nНастройка прервана. Запустить позже: vazir setup или /setup")
        return False, eff_cfg
