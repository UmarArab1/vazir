"""Автообнаружение доступных моделей у облачных LLM-провайдеров (OpenAI, Gemini, OpenRouter)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import List, Optional

from vazir.core.config import ModelConfig, VazirConfig


def discover_cloud_models(
    provider: str,
    api_key: str,
    *,
    base_url: Optional[str] = None,
    timeout: float = 3.0,
) -> List[str]:
    """Запрашивает список моделей у OpenAI / OpenRouter / Gemini (без сторонних библиотек)."""
    prov = provider.strip().lower()
    key = api_key.strip()
    if not key:
        return []
    try:
        if prov == "openai":
            base = (base_url or "https://api.openai.com/v1").rstrip("/")
            req = urllib.request.Request(
                f"{base}/models",
                headers={"Authorization": f"Bearer {key}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return sorted(
                str(item["id"])
                for item in (data.get("data") or [])
                if isinstance(item, dict) and item.get("id")
                and any(tok in str(item["id"]).lower() for tok in ("gpt-", "o1", "o3", "o4", "codex"))
            )
        if prov == "openrouter":
            base = (base_url or "https://openrouter.ai/api/v1").rstrip("/")
            req = urllib.request.Request(
                f"{base}/models",
                headers={"Authorization": f"Bearer {key}"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return [
                str(item["id"])
                for item in (data.get("data") or [])[:60]
                if isinstance(item, dict) and item.get("id")
            ]
        if prov == "gemini":
            base = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
            req = urllib.request.Request(
                f"{base}/models",
                headers={"x-goog-api-key": key},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            out: List[str] = []
            for item in (data.get("models") or []):
                if not isinstance(item, dict):
                    continue
                methods = item.get("supportedGenerationMethods") or []
                if methods and "generateContent" not in methods:
                    continue
                raw_name = str(item.get("name") or "").removeprefix("models/")
                if raw_name and "gemini" in raw_name.lower():
                    out.append(raw_name)
            return out
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return []
    return []


def merge_discovered_models(
    cfg: VazirConfig,
    provider: str,
    model_ids: List[str],
    *,
    api_key_env: Optional[str] = None,
    base_url: Optional[str] = None,
) -> int:
    """Добавляет обнаруженные облачные модели в cfg.models без дублирования."""
    if not model_ids:
        return 0
    prov = provider.strip().lower()
    existing_ids = {m.model for m in cfg.models if m.provider == prov}
    existing_names = {m.name for m in cfg.models}
    added = 0
    for mid in model_ids:
        if mid in existing_ids:
            continue
        cand_name = f"{prov}-{mid}"
        if cand_name in existing_names:
            continue
        low = mid.lower()
        tier = "fast" if any(t in low for t in ("mini", "flash", "lite", "haiku", "nano", "small")) else "primary"
        cfg.models.append(ModelConfig(
            name=cand_name,
            provider=prov,
            model=mid,
            api_key_env=api_key_env,
            base_url=base_url,
            tier=tier,
            priority=75 if tier == "primary" else 80,
            discovered=True,
        ))
        existing_ids.add(mid)
        existing_names.add(cand_name)
        added += 1
    return added
