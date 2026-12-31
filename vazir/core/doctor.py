"""Самодиагностика окружения vazir (vazir doctor / /doctor)."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, List

from vazir.context.extensions import load_extensions_registry
from vazir.core.config import VazirConfig, discover_ollama_models
from vazir.tools.lsp import LSPManager

if TYPE_CHECKING:
    from vazir.agent.router import ModelRouter


@dataclass
class DoctorCheck:
    """Одна строка диагностического отчёта."""

    status: str  # "OK" | "WARN" | "ERR"
    category: str
    message: str


def run_doctor(
    root: Path,
    cfg: VazirConfig,
    router: "ModelRouter",
    lsp: LSPManager,
    *,
    ollama_timeout: float = 1.0,
    ping: bool = False,
    ping_timeout: float = 5.0,
) -> List[DoctorCheck]:
    """Проверяет конфиги, ключи API, доступность Ollama, git, LSP-серверы и (при ping=True) отвечает ли LLM."""
    checks: List[DoctorCheck] = []

    if cfg.warnings:
        for w in cfg.warnings:
            checks.append(DoctorCheck("ERR", "config", w))
    else:
        loaded = ", ".join(sorted(cfg.config_files.keys())) or "встроенные настройки"
        checks.append(DoctorCheck("OK", "config", f"Конфигурация валидна ({loaded})"))

    env_seen = set()
    for m in cfg.models:
        if not m.enabled or not m.api_key_env or m.api_key_env in env_seen:
            continue
        env_seen.add(m.api_key_env)
        if m.resolve_api_key():
            checks.append(DoctorCheck("OK", "api-key", f"{m.provider}: переменная ${m.api_key_env} задана"))
        else:
            checks.append(DoctorCheck("WARN", "api-key", f"{m.provider}: не задана ${m.api_key_env}"))

    ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
    ollama_url = ollama_cfg.base_url if ollama_cfg else None
    ollama_tags = discover_ollama_models(ollama_url, timeout=ollama_timeout)
    if ollama_tags:
        preview = ", ".join(ollama_tags[:5])
        suffix = f" (+{len(ollama_tags) - 5})" if len(ollama_tags) > 5 else ""
        checks.append(DoctorCheck("OK", "ollama", f"Доступна, моделей: {len(ollama_tags)} ({preview}{suffix})"))
    else:
        checks.append(DoctorCheck("WARN", "ollama", f"Локальный сервер Ollama не запущен ({ollama_url or 'http://127.0.0.1:11434'})"))

    ready = router.available_models()
    if ready:
        checks.append(DoctorCheck("OK", "router", f"Готово моделей для запуска: {len(ready)} (режим: {router.selection_mode})"))
    else:
        checks.append(DoctorCheck("ERR", "router", "Нет ни одной готовой модели для запуска"))

    if shutil.which("git"):
        is_repo = (root / ".git").exists()
        checks.append(DoctorCheck("OK", "git", "git доступен" + (" (репозиторий найден)" if is_repo else " (каталог не git-репозиторий)")))
    else:
        checks.append(DoctorCheck("WARN", "git", "git не найден в PATH"))

    servers = lsp.available_servers()
    if servers:
        desc = ", ".join(f"{lang} ({cmd[0]})" for lang, cmd in sorted(servers.items()))
        checks.append(DoctorCheck("OK", "lsp", f"Найдены серверы: {desc}"))
    else:
        checks.append(DoctorCheck("WARN", "lsp", "LSP-серверы не установлены (проверка кода после правок пропущена)"))

    reg = load_extensions_registry(root)
    checks.append(DoctorCheck(
        "OK",
        "ext",
        f"Навыков: {len(reg.skills)}, команд: {len(reg.commands)}, расширений: {len(reg.extensions)}",
    ))
    mcp_count = len({**cfg.mcp_servers, **reg.mcp_servers})
    if mcp_count:
        checks.append(DoctorCheck("OK", "mcp", f"Настроено MCP-серверов: {mcp_count}"))

    if ping and ready:
        from vazir.agent.router import LLMMessage

        ping_msgs = [LLMMessage(role="user", content="Reply with OK.")]
        local_ollama = (ollama_url or "http://127.0.0.1:11434").rstrip("/")
        ping_count = 0
        ping_ok = 0
        for m in ready:
            if (
                m.provider == "ollama"
                and not ollama_tags
                and (m.base_url or "http://127.0.0.1:11434").rstrip("/") == local_ollama
            ):
                checks.append(
                    DoctorCheck("WARN", "ping", f"{m.name} ({m.provider}: {m.model}): пропущен (локальная Ollama не запущена)")
                )
                continue
            ping_count += 1
            probe_cfg = replace(m, timeout=max(1, int(ping_timeout)), max_tokens=16)
            t0 = time.monotonic()
            try:
                router._call_provider(probe_cfg, ping_msgs, None, thinking_override="off")
                ms = int((time.monotonic() - t0) * 1000)
                ping_ok += 1
                checks.append(DoctorCheck("OK", "ping", f"{m.name} ({m.provider}: {m.model}): OK ({ms} мс)"))
            except Exception as e:
                checks.append(
                    DoctorCheck("WARN", "ping", f"{m.name} ({m.provider}: {m.model}): {router._format_error(probe_cfg, e)}")
                )
        if ping_count > 0 and ping_ok == 0:
            checks.append(DoctorCheck("ERR", "ping", "Ни одна из проверенных моделей не ответила на тестовый запрос"))

    return checks


def format_doctor_report(checks: List[DoctorCheck]) -> str:
    icons = {"OK": "✓", "WARN": "!", "ERR": "✗"}
    lines = ["Диагностика vazir (doctor):"]
    for c in checks:
        lines.append(f"  [{icons.get(c.status, '?')} {c.status:<4}] {c.category:<8} — {c.message}")
    return "\n".join(lines)
