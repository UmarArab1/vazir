"""Общие типы, ошибки и утилиты разбора аргументов для провайдеров ModelRouter."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from vazir.core.config import ModelConfig


class RouterError(RuntimeError):
    """Ошибка вызова моделей (ни один провайдер в каскаде не ответил)."""


class TaskCancelled(RuntimeError):
    """Прерывание текущей задачи пользователем."""


class TruncatedToolCallError(ValueError):
    """Аргументы вызова инструмента оборвались по лимиту max_tokens."""


class ProviderHTTPError(RuntimeError):
    """Внутренняя HTTP-ошибка провайдера с разделением на retry и fallback."""

    def __init__(self, status_code: int, message: str, *, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.retriable = status_code in (429, 500, 502, 503, 504, 529)
        self.allow_fallback = status_code in (
            400, 401, 402, 403, 404, 408, 413, 422, 429, 500, 502, 503, 504, 529
        )


@dataclass
class ToolCall:
    """Вызов инструмента, запрошенный LLM."""

    id: str
    name: str
    arguments: Dict[str, Any]
    thought_signature: Optional[str] = None


@dataclass
class LLMMessage:
    """Унифицированное сообщение диалога для всех провайдеров."""

    role: str  # "system" | "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    tool_call_id: Optional[str] = None
    name: Optional[str] = None
    images: List[Dict[str, str]] = field(default_factory=list)


@dataclass
class LLMResponse:
    """Нормализованный ответ от выбранной модели каскада."""

    model_name: str
    provider: str
    model: str
    content: str = ""
    thinking: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)


def estimate_cost(cfg: ModelConfig, in_tok: int, out_tok: int) -> float:
    return (in_tok / 1000.0) * cfg.cost_per_1k_input + (out_tok / 1000.0) * cfg.cost_per_1k_output


def parse_tool_args(raw_args: Any, tool_name: str, *, truncated: bool = False) -> Dict[str, Any]:
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as e:
            if truncated:
                raise TruncatedToolCallError(
                    f"Вызов инструмента {tool_name} оборвался по лимиту max_tokens (незавершённый JSON)."
                ) from e
            raise ValueError(f"Некорректный JSON аргументов {tool_name}: {e}") from e
        if isinstance(parsed, dict):
            return parsed
        raise ValueError(f"Аргументы инструмента {tool_name} не являются JSON-объектом.")
    return {}
