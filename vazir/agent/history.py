"""Утилиты оценки токенов и поддержания целостности истории сообщений AgentLoop."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from vazir.agent.router import LLMMessage
from vazir.context.mapper import estimate_tokens


def messages_tokens(messages: List[LLMMessage]) -> int:
    total = 0
    for m in messages:
        total += estimate_tokens(m.content) + 4
        for tc in m.tool_calls:
            total += estimate_tokens(tc.name) + estimate_tokens(str(tc.arguments))
    return total


def tools_tokens(tools: Optional[List[Dict[str, Any]]]) -> int:
    if not tools:
        return 0
    return estimate_tokens(json.dumps(tools, ensure_ascii=False))


def format_chunk_for_summary(chunk: List[LLMMessage]) -> List[str]:
    lines: List[str] = []
    for m in chunk:
        parts: List[str] = []
        if m.content:
            parts.append(m.content[:400])
        if m.tool_calls:
            calls = ", ".join(tc.name for tc in m.tool_calls)
            parts.append(f"[tool_calls: {calls}]")
        if parts:
            lines.append(f"{m.role}: {' '.join(parts)}")
    return lines


def sanitize_tool_pairs(messages: List[LLMMessage]) -> None:
    """Удаляет осиротевшие role='tool' сообщения, потерявшие свой assistant(tool_calls)."""
    cleaned: List[LLMMessage] = []
    active_tool_ids: Optional[set[str]] = None
    for m in messages:
        if m.role == "assistant":
            cleaned.append(m)
            active_tool_ids = {tc.id for tc in m.tool_calls} if m.tool_calls else None
        elif m.role == "tool":
            if active_tool_ids is not None and (not m.tool_call_id or m.tool_call_id in active_tool_ids):
                cleaned.append(m)
        else:
            cleaned.append(m)
            active_tool_ids = None
    if len(cleaned) != len(messages):
        messages[:] = cleaned
