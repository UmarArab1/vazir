"""Каскад моделей с потоковым стримингом: OpenAI / Anthropic / Gemini / OpenRouter / Ollama."""

from __future__ import annotations

import errno
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from vazir.core.config import (
    ANTHROPIC_THINKING_BUDGETS,
    DEFAULT_COOLDOWN_SEC,
    DEFAULT_SUMMARY_SYSTEM_PROMPT,
    DEFAULT_SUMMARY_USER_PREFIX,
    GEMINI_THINKING_BUDGETS,
    MODEL_SELECTION_MODES,
    THINKING_LEVELS,
    ModelConfig,
)

_GEMINI_THINKING_BUDGETS: Dict[str, int] = GEMINI_THINKING_BUDGETS

def _is_gemini_legacy_budget_model(model_name: str) -> bool:
    m = model_name.lower().removeprefix("models/")
    return m.startswith(("gemini-2.5", "gemini-2.0"))

def _gemini_supports_minimal(model_name: str) -> bool:
    m = model_name.lower().removeprefix("models/")
    return "flash-lite" in m or m.startswith("gemini-3.6-flash") or "helium" in m

def _gemini_ignores_temperature(model_name: str) -> bool:
    m = model_name.lower().removeprefix("models/")
    return "helium" in m

def _build_gemini_thinking_config(model_name: str, level: str, *, include_thoughts: bool = True) -> Dict[str, Any]:
    """Собирает thinkingConfig по правилам Gemini 2.5 (thinkingBudget) vs Gemini 3/4/Helium (thinkingLevel)."""
    if _is_gemini_legacy_budget_model(model_name):
        if level == "auto":
            return {"includeThoughts": True} if include_thoughts else {}
        budget = _GEMINI_THINKING_BUDGETS.get(level, -1)
        cfg: Dict[str, Any] = {"thinkingBudget": budget}
        if budget != 0 and include_thoughts:
            cfg["includeThoughts"] = True
        return cfg

    # Gemini 3.x / 4.x / Helium: используем только thinkingLevel (thinkingBudget на Gemini 4 даёт HTTP 400).
    cfg = {}
    if level == "off":
        cfg["thinkingLevel"] = "minimal" if _gemini_supports_minimal(model_name) else "low"
        cfg["includeThoughts"] = False
        return cfg
    if level in ("minimal", "low", "medium", "high"):
        if level == "minimal" and not _gemini_supports_minimal(model_name):
            cfg["thinkingLevel"] = "low"
        else:
            cfg["thinkingLevel"] = level
    if include_thoughts:
        cfg["includeThoughts"] = True
    return cfg
_ANTHROPIC_THINKING_BUDGETS: Dict[str, int] = ANTHROPIC_THINKING_BUDGETS
_GEMINI_DROP_SCHEMA_KEYS = frozenset({
    "default", "additionalProperties", "$schema", "title", "$defs", "definitions", "examples",
})


class RouterError(RuntimeError):
    """Ошибка вызова моделей (ни один провайдер в каскаде не ответил)."""


class TaskCancelled(RuntimeError):
    """Прерывание текущей задачи пользователем."""


class _TruncatedToolCallError(ValueError):
    """Аргументы вызова инструмента оборвались по лимиту max_tokens."""


class _ProviderHTTPError(RuntimeError):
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


class ModelRouter:
    """Последовательно пробует модели из каскада (или выбранную модель) до успешного ответа."""

    _TRANSIENT_ERRORS = (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        json.JSONDecodeError,
    )

    def __init__(
        self,
        models: List[ModelConfig],
        *,
        active_model: Optional[str] = None,
        selection_mode: str = "auto",
        allow_fallback: bool = True,
        thinking_level: str = "auto",
        cooldown_sec: int = DEFAULT_COOLDOWN_SEC,
        max_retries: int = 2,
        retry_base_delay: float = 0.5,
    ) -> None:
        self.models = list(models)
        self.active_model: Optional[str] = None
        self.active_provider: Optional[str] = None
        self.selection_mode = selection_mode if selection_mode in MODEL_SELECTION_MODES else "auto"
        self.allow_fallback = allow_fallback
        self.thinking_level = thinking_level if thinking_level in THINKING_LEVELS else "auto"
        self.cooldown_sec = max(0, cooldown_sec)
        self._cooldowns: Dict[str, float] = {}
        self.max_retries = max(0, max_retries)
        self.retry_base_delay = max(0.0, retry_base_delay)
        if active_model:
            self.select_model(active_model)

    def mark_cooldown(self, model_name: str) -> None:
        if self.cooldown_sec > 0:
            self._cooldowns[model_name] = time.monotonic() + self.cooldown_sec

    def cooldown_remaining(self, model_name: str) -> int:
        until = self._cooldowns.get(model_name)
        if until is None:
            return 0
        rem = until - time.monotonic()
        if rem <= 0:
            self._cooldowns.pop(model_name, None)
            return 0
        return max(1, int(rem))

    def is_cooled_down(self, model_name: str) -> bool:
        return self.cooldown_remaining(model_name) > 0

    def set_thinking_level(self, level: str) -> Tuple[bool, str]:
        norm = level.strip().lower()
        if norm not in THINKING_LEVELS:
            return False, f"Неизвестный уровень '{level}'. Доступны: {', '.join(THINKING_LEVELS)}"
        self.thinking_level = norm
        return True, f"Глубина рассуждений (/think): {norm}"

    def _effective_thinking_level(
        self,
        cfg: ModelConfig,
        thinking_override: Optional[str] = None,
    ) -> str:
        if thinking_override is not None:
            return thinking_override
        if self.thinking_level != "auto":
            return self.thinking_level
        if cfg.thinking_level in THINKING_LEVELS:
            return cfg.thinking_level
        return "auto"

    def active_context_window(self) -> Optional[int]:
        avail = self.available_models()
        if avail and avail[0].context_window is not None:
            return avail[0].context_window
        return None

    def active_model_label(self) -> str:
        """Возвращает имя модели, заданное поставщиком (gpt-4.1, claude-..., и т.д.)."""
        if self.active_model:
            for cfg in self.models:
                if cfg.name == self.active_model:
                    return cfg.model
            return self.active_model
        avail = self.available_models()
        if avail:
            return avail[0].model
        return self.active_provider or "нет модели"

    def _find_model(self, query: str) -> Optional[ModelConfig]:
        q = query.strip().lower()
        for cfg in self.models:
            if cfg.enabled and (cfg.name.lower() == q or cfg.model.lower() == q):
                return cfg
        matches = self._find_partial_models(q)
        if len(matches) == 1:
            return matches[0]
        ready = [
            c for c in matches
            if c.provider == "ollama" or not c.api_key_env or c.resolve_api_key()
        ]
        if len(ready) == 1:
            return ready[0]
        return None

    def _find_partial_models(self, query: str) -> List[ModelConfig]:
        q = query.strip().lower()
        if len(q) < 2:
            return []
        return [
            cfg for cfg in self.models
            if cfg.enabled and (q in cfg.name.lower() or q in cfg.model.lower())
        ]

    def set_selection_mode(self, mode: str) -> Tuple[bool, str]:
        """Переключает режим автовыбора моделей (auto / primary / fast / manual)."""
        norm = mode.strip().lower()
        if norm not in MODEL_SELECTION_MODES:
            return False, f"Неизвестный режим '{mode}'. Доступны: {', '.join(MODEL_SELECTION_MODES)}"
        self.selection_mode = norm
        if norm != "manual":
            self.active_model = None
            self.active_provider = None
        return True, f"Режим выбора моделей: {norm}"

    def select_model(self, target: Optional[str]) -> Tuple[bool, str]:
        """Выбирает конкретную модель, провайдер (все его модели) или режим auto."""
        if target is None or target.strip().lower() in ("", "auto", "cascade"):
            self.active_model = None
            self.active_provider = None
            self.selection_mode = "auto"
            return True, "Включён каскадный режим выбора модели (auto)."

        q = target.strip().lower()
        found = self._find_model(q)
        if found is not None:
            self.active_model = found.name
            self.active_provider = None
            self.selection_mode = "manual"
            fb = "on" if self.allow_fallback else "off"
            prof = f", профиль: {found.name}" if found.name != found.model else ""
            if found.provider != "ollama" and found.api_key_env and not found.resolve_api_key():
                return True, f"Выбрана модель {found.model} ({found.provider}{prof}), но не задана переменная ${found.api_key_env}."
            return True, f"Активная модель: {found.model} ({found.provider}{prof}) [режим: manual, fallback: {fb}]"

        prov_models = [cfg for cfg in self.models if cfg.provider.lower() == q and cfg.enabled]
        if prov_models:
            self.active_model = None
            self.active_provider = q
            self.selection_mode = "manual"
            names = ", ".join(m.name for m in prov_models)
            return True, f"Выбран провайдер {q} (модели: {names})"

        ambiguous = self._find_partial_models(q)
        if len(ambiguous) > 1:
            names = ", ".join(m.name for m in ambiguous)
            return False, f"Неоднозначное совпадение '{target}': {names}. Уточните имя."

        known = ", ".join(m.name for m in self.models if m.enabled) or "(пусто)"
        return False, f"Модель или провайдер '{target}' не найдены. Доступные: {known}"

    def _apply_cooldown_order(self, candidates: List[ModelConfig]) -> List[ModelConfig]:
        if self.cooldown_sec <= 0 or len(candidates) <= 1:
            return candidates
        healthy = [c for c in candidates if not self.is_cooled_down(c.name)]
        cooled = [c for c in candidates if self.is_cooled_down(c.name)]
        return healthy + cooled

    def available_models(self) -> List[ModelConfig]:
        """Возвращает включённые модели в порядке приоритета, для которых есть ключ API."""
        ready: List[ModelConfig] = []
        for cfg in self.models:
            if not cfg.enabled:
                continue
            if cfg.provider == "ollama" or not cfg.api_key_env or cfg.resolve_api_key():
                ready.append(cfg)
        ready.sort(key=lambda c: c.priority)

        if self.active_model:
            pinned = [cfg for cfg in ready if cfg.name == self.active_model]
            if not pinned:
                return [] if not self.allow_fallback else self._apply_cooldown_order(ready)
            if not self.allow_fallback:
                return pinned
            rest = [cfg for cfg in ready if cfg.name != self.active_model]
            return pinned + self._apply_cooldown_order(rest)

        if self.active_provider:
            prov = [cfg for cfg in ready if cfg.provider.lower() == self.active_provider]
            if not prov:
                return [] if not self.allow_fallback else self._apply_cooldown_order(ready)
            if not self.allow_fallback:
                return prov
            rest = [cfg for cfg in ready if cfg.provider.lower() != self.active_provider]
            return self._apply_cooldown_order(prov) + self._apply_cooldown_order(rest)

        if self.selection_mode == "primary":
            primary = [cfg for cfg in ready if cfg.tier == "primary"]
            rest = [cfg for cfg in ready if cfg.tier != "primary"]
            ordered = primary if (primary and not self.allow_fallback) else (primary + rest)
            return self._apply_cooldown_order(ordered)
        if self.selection_mode == "fast":
            fast = [cfg for cfg in ready if cfg.tier == "fast"]
            rest = [cfg for cfg in ready if cfg.tier != "fast"]
            ordered = fast if (fast and not self.allow_fallback) else (fast + rest)
            return self._apply_cooldown_order(ordered)
        return self._apply_cooldown_order(ready)

    def fast_models(self) -> List[ModelConfig]:
        """Возвращает доступные модели уровня fast (для фоновых задач и сжатия истории)."""
        items = [
            cfg for cfg in self.models
            if cfg.enabled and cfg.tier == "fast"
            and (cfg.provider == "ollama" or not cfg.api_key_env or cfg.resolve_api_key())
        ]
        items.sort(key=lambda c: c.priority)
        return items

    @staticmethod
    def _format_error(cfg: ModelConfig, exc: Exception) -> str:
        if isinstance(exc, urllib.error.URLError):
            reason = exc.reason
            err_no = getattr(reason, "errno", None)
            if isinstance(reason, ConnectionRefusedError) or err_no in (errno.ECONNREFUSED, 10061):
                if cfg.provider == "ollama":
                    return f"сервер Ollama не запущен ({cfg.base_url or 'http://localhost:11434'})"
                return f"не удалось подключиться к {cfg.provider} ({cfg.base_url or 'API'})"
            if isinstance(reason, TimeoutError):
                return f"таймаут подключения к {cfg.provider} ({cfg.timeout}с)"
            return str(reason or exc)
        if isinstance(exc, ConnectionRefusedError) or getattr(exc, "errno", None) in (errno.ECONNREFUSED, 10061):
            if cfg.provider == "ollama":
                return f"сервер Ollama не запущен ({cfg.base_url or 'http://localhost:11434'})"
            return f"не удалось подключиться к {cfg.provider}"
        if isinstance(exc, TimeoutError):
            return f"таймаут ответа ({cfg.timeout}с)"
        return str(exc)

    def summarize_history(self, transcript: str) -> Optional[str]:
        """Сжимает старые шаги диалога с помощью fast-модели (возвращает None при недоступности)."""
        candidates = self.fast_models()
        if not candidates or not transcript.strip():
            return None
        prompt = DEFAULT_SUMMARY_USER_PREFIX + transcript[:12_000]
        msgs = [
            LLMMessage(role="system", content=DEFAULT_SUMMARY_SYSTEM_PROMPT),
            LLMMessage(role="user", content=prompt),
        ]
        for cfg in candidates:
            try:
                resp = self._call_provider(cfg, msgs, None, thinking_override="off")
                if resp.content.strip():
                    return resp.content.strip()
            except Exception:
                continue
        return None

    def model_table_data(self) -> Tuple[List[Dict[str, str]], List[str]]:
        """Возвращает (готовые модели с нумерацией, заметки о провайдерах без ключей) для CLI."""
        avail = self.available_models()
        ready_names = {c.name for c in avail}
        first_ready = avail[0].name if avail else None
        ready_rows: List[Dict[str, str]] = []
        missing_notes: List[str] = []
        missing_seen: set[str] = set()
        idx = 1
        for cfg in self.models:
            if not cfg.enabled:
                continue
            has_key = cfg.provider == "ollama" or not cfg.api_key_env or bool(cfg.resolve_api_key())
            is_active = self.active_model == cfg.name or (
                self.active_model is None and cfg.name == first_ready and cfg.name in ready_names
            )
            if not has_key and not is_active:
                tag = f"{cfg.provider} (${cfg.api_key_env})"
                if tag not in missing_seen:
                    missing_seen.add(tag)
                    missing_notes.append(tag)
                continue
            cd_sec = self.cooldown_remaining(cfg.name)
            if not has_key:
                status = f"missing ${cfg.api_key_env}"
            elif cd_sec > 0:
                status = f"cooldown {cd_sec}s" + (" (active)" if is_active else "")
            elif is_active:
                status = "● active"
            elif cfg.provider == "ollama" or not cfg.api_key_env:
                status = "local"
            else:
                status = "ready"
            ready_rows.append({
                "idx": str(idx),
                "name": cfg.name,
                "provider": cfg.provider,
                "model": cfg.model,
                "tier": cfg.tier,
                "status": status,
                "active": "1" if is_active else "",
            })
            idx += 1
        return ready_rows, missing_notes

    def status_lines(self) -> List[str]:
        """Форматирует список моделей каскада для вывода в TUI."""
        avail = self.available_models()
        ready_names = {c.name for c in avail}
        first_ready = avail[0].name if avail else None
        lines: List[str] = [f"  Режим: {self.selection_mode} (fallback={'on' if self.allow_fallback else 'off'})"]
        for cfg in self.models:
            if not cfg.enabled:
                state = "disabled"
            elif cfg.provider == "ollama" or not cfg.api_key_env:
                state = "local/ready"
            elif cfg.resolve_api_key():
                state = "key found"
            else:
                state = f"missing ${cfg.api_key_env}"
            tags = [state]
            if cfg.tier != "primary":
                tags.append(f"tier:{cfg.tier}")
            cd_sec = self.cooldown_remaining(cfg.name)
            if cd_sec > 0:
                tags.append(f"cooldown {cd_sec}s")
            if self.active_model == cfg.name or (
                self.active_model is None and cfg.name == first_ready and cfg.name in ready_names
            ):
                tags.append("active")
            lines.append(f"  - {cfg.name} ({cfg.provider}: {cfg.model}) [{', '.join(tags)}]")
        return lines

    @staticmethod
    def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelled("Задача остановлена пользователем.")

    @classmethod
    def _sleep_cancelable(cls, delay: float, cancel_event: Optional[threading.Event]) -> None:
        if delay <= 0:
            return
        if cancel_event is not None:
            cancel_event.wait(delay)
            cls._check_cancel(cancel_event)
        else:
            time.sleep(delay)

    @staticmethod
    def _close_stream_quietly(resp: Any) -> None:
        """Принудительно закрывает сокет и поток HTTP-ответа для мгновенной отмены чтения."""
        sock = None
        for owner in (resp, getattr(resp, "fp", None), getattr(getattr(resp, "fp", None), "raw", None)):
            cand = getattr(owner, "_sock", None) if owner is not None else None
            if cand is not None:
                sock = cand
                break
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        try:
            resp.close()
        except Exception:
            pass

    @classmethod
    def _iter_stream_lines(cls, resp: Any, cancel_event: Optional[threading.Event]):
        """Итерирует строки потока с немедленным прерыванием при установке cancel_event."""
        if cancel_event is None:
            for raw_line in resp:
                yield raw_line
            return
        done_ev = threading.Event()

        def _watch() -> None:
            while not done_ev.is_set():
                if cancel_event.wait(timeout=0.05):
                    cls._close_stream_quietly(resp)
                    return

        watcher = threading.Thread(target=_watch, daemon=True, name="vazir-stream-cancel")
        watcher.start()
        try:
            for raw_line in resp:
                cls._check_cancel(cancel_event)
                yield raw_line
        except (OSError, ValueError, http.client.HTTPException):
            cls._check_cancel(cancel_event)
            raise
        finally:
            done_ev.set()
            watcher.join(timeout=0.3)

    def _invoke_with_retry(
        self,
        cfg: ModelConfig,
        fn: Callable[[], LLMResponse],
        *,
        can_retry: Callable[[], bool],
        cancel_event: Optional[threading.Event] = None,
    ) -> LLMResponse:
        for attempt in range(self.max_retries + 1):
            self._check_cancel(cancel_event)
            try:
                return fn()
            except TaskCancelled:
                raise
            except urllib.error.HTTPError as e:
                ra = self._parse_retry_after(e.headers.get("Retry-After") if e.headers else None)
                err = _ProviderHTTPError(e.code, f"HTTP {e.code} {e.reason}", retry_after=ra)
                if err.retriable and attempt < self.max_retries and can_retry():
                    delay = self.retry_base_delay * (2 ** attempt)
                    if err.retry_after is not None:
                        delay = min(15.0, max(delay, err.retry_after))
                    self._sleep_cancelable(delay, cancel_event)
                    continue
                raise err from e
            except _ProviderHTTPError as e:
                if e.retriable and attempt < self.max_retries and can_retry():
                    delay = self.retry_base_delay * (2 ** attempt)
                    if e.retry_after is not None:
                        delay = min(15.0, max(delay, e.retry_after))
                    self._sleep_cancelable(delay, cancel_event)
                    continue
                raise
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
                if attempt < self.max_retries and can_retry():
                    self._sleep_cancelable(self.retry_base_delay * (2 ** attempt), cancel_event)
                    continue
                raise
        raise AssertionError("unreachable")

    def chat(
        self,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> LLMResponse:
        errors: List[str] = []
        candidates = self.available_models()
        if not candidates:
            raise RouterError(
                "Нет доступных моделей: задайте OPENAI_API_KEY / ANTHROPIC_API_KEY / "
                "GEMINI_API_KEY / OPENROUTER_API_KEY или запустите локальную Ollama."
            )

        for cfg in candidates:
            self._check_cancel(cancel_event)
            try:
                return self._invoke_with_retry(
                    cfg,
                    lambda c=cfg: self._call_provider(c, messages, tools),
                    can_retry=lambda: True,
                    cancel_event=cancel_event,
                )
            except TaskCancelled:
                raise
            except _ProviderHTTPError as e:
                if e.retriable or e.status_code >= 500:
                    self.mark_cooldown(cfg.name)
                errors.append(f"{cfg.name} ({cfg.provider}): {e}")
                if not e.allow_fallback or not self.allow_fallback:
                    break
            except self._TRANSIENT_ERRORS as e:
                self.mark_cooldown(cfg.name)
                errors.append(f"{cfg.name} ({cfg.provider}): {self._format_error(cfg, e)}")
                if not self.allow_fallback:
                    break

        raise RouterError("Все модели в каскаде завершились с ошибкой:\n" + "\n".join(errors))

    def chat_stream(
        self,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        on_token: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> LLMResponse:
        """Выполняет запрос с потоковым выводом токенов (или делегирует переопределённому chat)."""
        if on_token is None and on_thinking is None:
            if type(self).chat is not ModelRouter.chat:
                self._check_cancel(cancel_event)
                return self.chat(messages, tools)
            return self.chat(messages, tools, cancel_event=cancel_event)

        # Совместимость с тестовыми подклассами, переопределяющими только chat().
        if type(self).chat is not ModelRouter.chat and type(self).chat_stream is ModelRouter.chat_stream:
            self._check_cancel(cancel_event)
            resp = self.chat(messages, tools)
            if resp.thinking and on_thinking is not None:
                on_thinking(resp.thinking)
            if resp.content and on_token is not None:
                on_token(resp.content)
            return resp

        errors: List[str] = []
        candidates = self.available_models()
        if not candidates:
            raise RouterError(
                "Нет доступных моделей: задайте OPENAI_API_KEY / ANTHROPIC_API_KEY / "
                "GEMINI_API_KEY / OPENROUTER_API_KEY или запустите локальную Ollama."
            )

        for cfg in candidates:
            self._check_cancel(cancel_event)
            emitted = False

            def _emit(chunk: str) -> None:
                nonlocal emitted
                self._check_cancel(cancel_event)
                if chunk:
                    emitted = True
                    if on_token is not None:
                        on_token(chunk)

            def _emit_thinking(chunk: str) -> None:
                nonlocal emitted
                self._check_cancel(cancel_event)
                if chunk and on_thinking is not None:
                    emitted = True
                    on_thinking(chunk)

            try:
                return self._invoke_with_retry(
                    cfg,
                    lambda c=cfg, cb=_emit, tcb=(_emit_thinking if on_thinking is not None else None): self._call_provider_stream(
                        c, messages, tools, cb, on_thinking=tcb, cancel_event=cancel_event
                    ),
                    can_retry=lambda: not emitted,
                    cancel_event=cancel_event,
                )
            except TaskCancelled:
                raise
            except _ProviderHTTPError as e:
                if e.retriable or e.status_code >= 500:
                    self.mark_cooldown(cfg.name)
                errors.append(f"{cfg.name} ({cfg.provider}): {e}")
                if emitted or not e.allow_fallback or not self.allow_fallback:
                    break
            except self._TRANSIENT_ERRORS as e:
                self.mark_cooldown(cfg.name)
                errors.append(f"{cfg.name} ({cfg.provider}): {self._format_error(cfg, e)}")
                if emitted or not self.allow_fallback:
                    break

        raise RouterError("Все модели в каскаде завершились с ошибкой:\n" + "\n".join(errors))

    def _call_provider(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        if cfg.provider in ("openai", "openrouter"):
            return self._call_openai_compat(cfg, messages, tools, thinking_override=thinking_override)
        if cfg.provider == "anthropic":
            return self._call_anthropic(cfg, messages, tools, thinking_override=thinking_override)
        if cfg.provider == "gemini":
            return self._call_gemini(cfg, messages, tools, thinking_override=thinking_override)
        if cfg.provider == "ollama":
            return self._call_ollama(cfg, messages, tools, thinking_override=thinking_override)
        raise ValueError(f"Неизвестный провайдер: {cfg.provider}")

    def _call_provider_stream(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        on_token: Callable[[str], None],
        *,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        if cfg.provider in ("openai", "openrouter"):
            return self._call_openai_compat_stream(
                cfg,
                messages,
                tools,
                on_token,
                on_thinking=on_thinking,
                cancel_event=cancel_event,
                thinking_override=thinking_override,
            )
        if cfg.provider == "anthropic":
            return self._call_anthropic_stream(
                cfg,
                messages,
                tools,
                on_token,
                on_thinking=on_thinking,
                cancel_event=cancel_event,
                thinking_override=thinking_override,
            )
        if cfg.provider == "gemini":
            return self._call_gemini_stream(
                cfg,
                messages,
                tools,
                on_token,
                on_thinking=on_thinking,
                cancel_event=cancel_event,
                thinking_override=thinking_override,
            )
        if cfg.provider == "ollama":
            return self._call_ollama_stream(
                cfg,
                messages,
                tools,
                on_token,
                on_thinking=on_thinking,
                cancel_event=cancel_event,
                thinking_override=thinking_override,
            )
        raise ValueError(f"Неизвестный провайдер: {cfg.provider}")

    @staticmethod
    def _parse_retry_after(raw: Optional[str]) -> Optional[float]:
        if not raw:
            return None
        try:
            val = float(raw.strip())
            return min(15.0, max(0.0, val))
        except ValueError:
            return None

    @classmethod
    def _open_stream(cls, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int):
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode('utf-8', errors='replace').strip()
            except OSError:
                pass
            detail = f": {body[:300]}" if body else ""
            ra = cls._parse_retry_after(e.headers.get("Retry-After") if e.headers else None)
            raise _ProviderHTTPError(e.code, f"HTTP {e.code} {e.reason}{detail}", retry_after=ra) from e

    @classmethod
    def _post_json(cls, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
        with cls._open_stream(url, payload, headers, timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))

    @staticmethod
    def _estimate_cost(cfg: ModelConfig, in_tok: int, out_tok: int) -> float:
        return (in_tok / 1000.0) * cfg.cost_per_1k_input + (out_tok / 1000.0) * cfg.cost_per_1k_output

    @staticmethod
    def _parse_tool_args(raw_args: Any, tool_name: str, *, truncated: bool = False) -> Dict[str, Any]:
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
                    raise _TruncatedToolCallError(
                        f"Вызов инструмента {tool_name} оборвался по лимиту max_tokens (незавершённый JSON)."
                    ) from e
                raise ValueError(f"Некорректный JSON аргументов {tool_name}: {e}") from e
            if isinstance(parsed, dict):
                return parsed
            raise ValueError(f"Аргументы инструмента {tool_name} не являются JSON-объектом.")
        return {}

    def _openai_request(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        *,
        stream: bool,
        thinking_override: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any], Dict[str, str]]:
        api_key = cfg.resolve_api_key()
        if cfg.api_key_env and not api_key:
            raise ValueError(f"Не задана переменная окружения {cfg.api_key_env}")

        base = (cfg.base_url or "https://api.openai.com/v1").rstrip('/')
        url = f"{base}/chat/completions"
        payload: Dict[str, Any] = {
            "model": cfg.model,
            "temperature": cfg.temperature,
            "max_tokens": cfg.max_tokens,
            "messages": [self._to_openai_msg(m) for m in messages],
            "stream": stream,
        }
        if stream and cfg.provider in ("openai", "openrouter"):
            payload["stream_options"] = {"include_usage": True}
        tl = self._effective_thinking_level(cfg, thinking_override)
        if tl in ("low", "medium", "high"):
            payload["reasoning_effort"] = tl
        if tools:
            payload["tools"] = tools
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        return url, payload, headers

    def _call_openai_compat(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload, headers = self._openai_request(
            cfg, messages, tools, stream=False, thinking_override=thinking_override
        )
        data = self._post_json(url, payload, headers, cfg.timeout)

        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Пустой список choices в ответе API.")
        choice = choices[0].get("message", {})
        finish_reason = str(choices[0].get("finish_reason") or "")
        tcalls: List[ToolCall] = []
        trunc_notes: List[str] = []
        for idx, tc in enumerate(choice.get("tool_calls") or []):
            fn = tc.get("function", {})
            fn_name = str(fn.get("name", ""))
            try:
                args = self._parse_tool_args(
                    fn.get("arguments", "{}"), fn_name, truncated=(finish_reason == "length")
                )
            except _TruncatedToolCallError as exc:
                trunc_notes.append(f"[{exc} Разбей правку на меньшие шаги.]")
                continue
            tcalls.append(ToolCall(id=tc.get("id", f"call_{idx}"), name=fn_name, arguments=args))

        usage = data.get("usage", {})
        in_tok = int(usage.get("prompt_tokens", 0))
        out_tok = int(usage.get("completion_tokens", 0))
        cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        think_tok = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0))
        cost_usd = self._estimate_cost(cfg, in_tok, out_tok)
        if cost_usd == 0.0 and usage.get("cost") is not None:
            try:
                cost_usd = max(0.0, float(usage["cost"]))
            except (TypeError, ValueError):
                pass
        thinking = str(choice.get("reasoning_content") or choice.get("reasoning") or "")
        content_text = choice.get("content") or ""
        if trunc_notes:
            content_text = (content_text + "\n\n" + "\n".join(trunc_notes)).strip()
        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content=content_text,
            thinking=thinking,
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached,
            thinking_tokens=think_tok,
            cost_usd=cost_usd,
            raw=data,
        )

    def _call_openai_compat_stream(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        on_token: Callable[[str], None],
        *,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload, headers = self._openai_request(
            cfg, messages, tools, stream=True, thinking_override=thinking_override
        )
        content_parts: List[str] = []
        thought_parts: List[str] = []
        tc_acc: Dict[int, Dict[str, Any]] = {}
        slot_map: Dict[int, int] = {}
        in_tok = 0
        out_tok = 0
        cached = 0
        think_tok = 0
        stream_cost: Optional[float] = None
        finish_reason = ""

        with self._open_stream(url, payload, headers, cfg.timeout) as resp:
            for raw_line in self._iter_stream_lines(resp, cancel_event):
                self._check_cancel(cancel_event)
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                chunk = json.loads(data_str)
                if chunk.get("error"):
                    err_obj = chunk["error"]
                    msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise _ProviderHTTPError(503, f"SSE error: {msg}")
                if isinstance(chunk.get("usage"), dict):
                    in_tok = int(chunk["usage"].get("prompt_tokens", in_tok))
                    out_tok = int(chunk["usage"].get("completion_tokens", out_tok))
                    cached = int((chunk["usage"].get("prompt_tokens_details") or {}).get("cached_tokens", cached))
                    think_tok = int((chunk["usage"].get("completion_tokens_details") or {}).get("reasoning_tokens", think_tok))
                    if chunk["usage"].get("cost") is not None:
                        try:
                            stream_cost = max(0.0, float(chunk["usage"]["cost"]))
                        except (TypeError, ValueError):
                            pass
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                if choices[0].get("finish_reason"):
                    finish_reason = str(choices[0]["finish_reason"])
                delta = choices[0].get("delta") or {}
                t_chunk = delta.get("reasoning_content") or delta.get("reasoning")
                if t_chunk:
                    t_str = str(t_chunk)
                    thought_parts.append(t_str)
                    if on_thinking is not None:
                        on_thinking(t_str)
                text = delta.get("content")
                if text:
                    content_parts.append(text)
                    on_token(text)
                for tc in delta.get("tool_calls") or []:
                    raw_idx = int(tc.get("index", 0))
                    tc_id = str(tc.get("id") or "")
                    slot = slot_map.get(raw_idx, raw_idx)
                    if tc_id and slot in tc_acc and tc_acc[slot]["id"] != tc_id and (
                        tc_acc[slot]["name"] or tc_acc[slot]["args"]
                    ):
                        slot = (max(tc_acc.keys()) + 1) if tc_acc else 0
                    slot_map[raw_idx] = slot
                    entry = tc_acc.setdefault(slot, {"id": tc_id or f"call_{slot}", "name": "", "args": []})
                    if tc_id:
                        entry["id"] = tc_id
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        entry["args"].append(str(fn["arguments"]))

        if finish_reason == "length":
            note = "\n\n[Ответ обрезан по лимиту max_tokens]"
            content_parts.append(note)
            on_token(note)

        tcalls: List[ToolCall] = []
        for _, entry in sorted(tc_acc.items()):
            try:
                args = self._parse_tool_args(
                    "".join(entry["args"]), entry["name"], truncated=(finish_reason == "length")
                )
            except _TruncatedToolCallError as exc:
                t_note = f"\n\n[{exc} Разбей правку на меньшие шаги.]"
                content_parts.append(t_note)
                on_token(t_note)
                continue
            tcalls.append(ToolCall(id=entry["id"], name=entry["name"], arguments=args))
        cost_usd = self._estimate_cost(cfg, in_tok, out_tok)
        if cost_usd == 0.0 and stream_cost is not None:
            cost_usd = stream_cost
        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content="".join(content_parts),
            thinking="".join(thought_parts),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached,
            thinking_tokens=think_tok,
            cost_usd=cost_usd,
        )

    @staticmethod
    def _append_anthropic_user_block(anthropic_msgs: List[Dict[str, Any]], block: Dict[str, Any]) -> None:
        if anthropic_msgs and anthropic_msgs[-1]["role"] == "user":
            prev_content = anthropic_msgs[-1]["content"]
            if isinstance(prev_content, list):
                prev_content.append(block)
            else:
                anthropic_msgs[-1]["content"] = [{"type": "text", "text": str(prev_content)}, block]
        else:
            anthropic_msgs.append({"role": "user", "content": [block]})

    def _anthropic_request(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        *,
        stream: bool,
        thinking_override: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any], Dict[str, str]]:
        api_key = cfg.resolve_api_key()
        if not api_key:
            raise ValueError(f"Не задана переменная окружения {cfg.api_key_env}")

        base = (cfg.base_url or "https://api.anthropic.com/v1").rstrip('/')
        url = f"{base}/messages"
        system_parts: List[str] = []
        anthropic_msgs: List[Dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                if m.content:
                    system_parts.append(m.content)
            elif m.role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": m.tool_call_id or "",
                    "content": m.content,
                }
                self._append_anthropic_user_block(anthropic_msgs, block)
            elif m.role == "assistant":
                if m.tool_calls:
                    blocks: List[Dict[str, Any]] = []
                    if m.content:
                        blocks.append({"type": "text", "text": m.content})
                    for tc in m.tool_calls:
                        blocks.append({
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        })
                    anthropic_msgs.append({"role": "assistant", "content": blocks})
                elif m.content:
                    anthropic_msgs.append({"role": "assistant", "content": m.content})
            else:
                if m.images:
                    if m.content:
                        self._append_anthropic_user_block(anthropic_msgs, {"type": "text", "text": m.content})
                    for img in m.images:
                        if img.get("data"):
                            self._append_anthropic_user_block(
                                anthropic_msgs,
                                {
                                    "type": "image",
                                    "source": {
                                        "type": "base64",
                                        "media_type": img.get("mime_type", "image/png"),
                                        "data": img["data"],
                                    },
                                },
                            )
                elif anthropic_msgs and anthropic_msgs[-1]["role"] == "user":
                    self._append_anthropic_user_block(anthropic_msgs, {"type": "text", "text": m.content})
                else:
                    anthropic_msgs.append({"role": "user", "content": m.content})

        payload: Dict[str, Any] = {
            "model": cfg.model,
            "max_tokens": cfg.max_tokens,
            "temperature": cfg.temperature,
            "messages": anthropic_msgs,
            "stream": stream,
        }
        tl = self._effective_thinking_level(cfg, thinking_override)
        if tl in _ANTHROPIC_THINKING_BUDGETS:
            budget = _ANTHROPIC_THINKING_BUDGETS[tl]
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            # Anthropic требует temperature=1 и max_tokens > budget_tokens при включённом thinking.
            payload["temperature"] = 1
            if payload["max_tokens"] <= budget:
                payload["max_tokens"] = budget + 2048
        if system_parts:
            payload["system"] = [
                {
                    "type": "text",
                    "text": "\n\n".join(system_parts),
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        if tools:
            anthropic_tools = [
                {
                    "name": t["function"]["name"],
                    "description": t["function"].get("description", ""),
                    "input_schema": t["function"].get("parameters", {"type": "object", "properties": {}}),
                }
                for t in tools
                if "function" in t
            ]
            if anthropic_tools:
                anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
                payload["tools"] = anthropic_tools
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        return url, payload, headers

    def _call_anthropic(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload, headers = self._anthropic_request(
            cfg, messages, tools, stream=False, thinking_override=thinking_override
        )
        data = self._post_json(url, payload, headers, cfg.timeout)

        text_parts: List[str] = []
        thought_parts: List[str] = []
        tcalls: List[ToolCall] = []
        for block in data.get("content", []):
            if block.get("type") == "thinking":
                t = block.get("thinking", "")
                if t:
                    thought_parts.append(str(t))
            elif block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tcalls.append(ToolCall(
                    id=block.get("id", ""),
                    name=block.get("name", ""),
                    arguments=dict(block.get("input") or {}),
                ))

        content = "\n".join(text_parts)
        if data.get("stop_reason") == "max_tokens":
            content += "\n\n[Ответ обрезан по лимиту max_tokens]"

        usage = data.get("usage", {})
        in_tok = int(usage.get("input_tokens", 0))
        out_tok = int(usage.get("output_tokens", 0))
        cached = int(usage.get("cache_read_input_tokens", 0))
        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content=content,
            thinking="\n".join(thought_parts),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached,
            cost_usd=self._estimate_cost(cfg, in_tok, out_tok),
            raw=data,
        )

    def _call_anthropic_stream(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        on_token: Callable[[str], None],
        *,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload, headers = self._anthropic_request(
            cfg, messages, tools, stream=True, thinking_override=thinking_override
        )
        text_parts: List[str] = []
        thought_parts: List[str] = []
        tool_blocks: Dict[int, Dict[str, Any]] = {}
        in_tok = 0
        out_tok = 0
        cached = 0
        stop_reason = ""

        with self._open_stream(url, payload, headers, cfg.timeout) as resp:
            for raw_line in self._iter_stream_lines(resp, cancel_event):
                self._check_cancel(cancel_event)
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                ev = json.loads(data_str)
                ev_type = ev.get("type")
                if ev_type == "error":
                    err_obj = ev.get("error") or {}
                    msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    raise _ProviderHTTPError(503, f"SSE error: {msg}")
                if ev_type == "message_start":
                    usage = (ev.get("message") or {}).get("usage") or {}
                    in_tok = int(usage.get("input_tokens", in_tok))
                    cached = int(usage.get("cache_read_input_tokens", cached))
                elif ev_type == "content_block_start":
                    idx = int(ev.get("index", 0))
                    cb = ev.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        tool_blocks[idx] = {
                            "id": cb.get("id", ""),
                            "name": cb.get("name", ""),
                            "json_parts": [],
                        }
                elif ev_type == "content_block_delta":
                    idx = int(ev.get("index", 0))
                    delta = ev.get("delta") or {}
                    if delta.get("type") == "thinking_delta":
                        t_chunk = delta.get("thinking", "")
                        if t_chunk:
                            thought_parts.append(t_chunk)
                            if on_thinking is not None:
                                on_thinking(t_chunk)
                    elif delta.get("type") == "text_delta":
                        chunk = delta.get("text", "")
                        if chunk:
                            text_parts.append(chunk)
                            on_token(chunk)
                    elif delta.get("type") == "input_json_delta" and idx in tool_blocks:
                        tool_blocks[idx]["json_parts"].append(delta.get("partial_json", ""))
                elif ev_type == "message_delta":
                    delta = ev.get("delta") or {}
                    if delta.get("stop_reason"):
                        stop_reason = str(delta["stop_reason"])
                    usage = ev.get("usage") or {}
                    out_tok = int(usage.get("output_tokens", out_tok))
                elif ev_type == "message_stop":
                    break

        if stop_reason == "max_tokens":
            note = "\n\n[Ответ обрезан по лимиту max_tokens]"
            text_parts.append(note)
            on_token(note)

        tcalls: List[ToolCall] = []
        for _, entry in sorted(tool_blocks.items()):
            try:
                args = self._parse_tool_args(
                    "".join(entry["json_parts"]), entry["name"], truncated=(stop_reason == "max_tokens")
                )
            except _TruncatedToolCallError as exc:
                t_note = f"\n\n[{exc} Разбей правку на меньшие шаги.]"
                text_parts.append(t_note)
                on_token(t_note)
                continue
            tcalls.append(ToolCall(id=entry["id"], name=entry["name"], arguments=args))
        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content="".join(text_parts),
            thinking="".join(thought_parts),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached,
            cost_usd=self._estimate_cost(cfg, in_tok, out_tok),
        )

    @classmethod
    def _sanitize_gemini_schema(cls, schema: Any, *, is_root: bool = False) -> Optional[Dict[str, Any]]:
        if not isinstance(schema, dict):
            return None
        cleaned: Dict[str, Any] = {}
        for k, v in schema.items():
            if k in _GEMINI_DROP_SCHEMA_KEYS:
                continue
            if k == "properties" and isinstance(v, dict):
                sub_props: Dict[str, Any] = {}
                for pk, pv in v.items():
                    sub = cls._sanitize_gemini_schema(pv, is_root=False)
                    if sub is not None:
                        sub_props[pk] = sub
                if sub_props:
                    cleaned["properties"] = sub_props
            elif k == "items" and isinstance(v, dict):
                sub_items = cls._sanitize_gemini_schema(v, is_root=False)
                if sub_items is not None:
                    cleaned["items"] = sub_items
            else:
                cleaned[k] = v

        if cleaned.get("type") == "object" and not cleaned.get("properties"):
            if is_root:
                return None
            cleaned.pop("required", None)
        elif "required" in cleaned and isinstance(cleaned.get("properties"), dict):
            valid_keys = set(cleaned["properties"].keys())
            req = [r for r in cleaned["required"] if r in valid_keys]
            if req:
                cleaned["required"] = req
            else:
                cleaned.pop("required", None)
        return cleaned

    def _gemini_request(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        *,
        stream: bool,
        thinking_override: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any], Dict[str, str]]:
        api_key = cfg.resolve_api_key()
        if not api_key:
            raise ValueError(f"Не задана переменная окружения {cfg.api_key_env}")

        base = (cfg.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip('/')
        model_path = cfg.model if cfg.model.startswith("models/") else f"models/{cfg.model}"
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{base}/{model_path}:{action}"

        system_parts: List[str] = []
        contents: List[Dict[str, Any]] = []
        for m in messages:
            if m.role == "system":
                if m.content:
                    system_parts.append(m.content)
            elif m.role == "tool":
                fr: Dict[str, Any] = {
                    "name": m.name or "",
                    "response": {"result": m.content},
                }
                if m.tool_call_id and not m.tool_call_id.startswith("gemini_"):
                    fr["id"] = m.tool_call_id
                part = {"functionResponse": fr}
                # Параллельные functionResponse в одном шаге группируются в один user turn.
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and all("functionResponse" in p for p in contents[-1]["parts"])
                ):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
            elif m.role == "assistant":
                parts: List[Dict[str, Any]] = []
                if m.content:
                    parts.append({"text": m.content})
                for tc in m.tool_calls:
                    fc_part: Dict[str, Any] = {
                        "functionCall": {"name": tc.name, "args": tc.arguments},
                    }
                    if tc.thought_signature:
                        fc_part["thoughtSignature"] = tc.thought_signature
                    parts.append(fc_part)
                if parts:
                    contents.append({"role": "model", "parts": parts})
            else:
                user_parts: List[Dict[str, Any]] = []
                if m.content or not m.images:
                    user_parts.append({"text": m.content})
                for img in m.images:
                    if img.get("data"):
                        user_parts.append({
                            "inlineData": {
                                "mimeType": img.get("mime_type", "image/png"),
                                "data": img["data"],
                            }
                        })
                if contents and contents[-1]["role"] == "user":
                    contents[-1]["parts"].extend(user_parts)
                else:
                    contents.append({"role": "user", "parts": user_parts})

        gen_cfg: Dict[str, Any] = {
            "maxOutputTokens": cfg.max_tokens,
        }
        if not _gemini_ignores_temperature(cfg.model):
            gen_cfg["temperature"] = cfg.temperature
        tl = self._effective_thinking_level(cfg, thinking_override)
        include_thoughts = thinking_override != "off"
        thinking_cfg = _build_gemini_thinking_config(
            cfg.model, tl, include_thoughts=include_thoughts
        )
        if thinking_cfg:
            gen_cfg["thinkingConfig"] = thinking_cfg
        payload: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if tools:
            decls: List[Dict[str, Any]] = []
            for t in tools:
                if "function" not in t:
                    continue
                fn = t["function"]
                decl: Dict[str, Any] = {
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                }
                sanitized_params = self._sanitize_gemini_schema(fn.get("parameters"), is_root=True)
                if sanitized_params:
                    decl["parameters"] = sanitized_params
                decls.append(decl)
            if decls:
                payload["tools"] = [{"functionDeclarations": decls}]

        return url, payload, {"x-goog-api-key": api_key}

    def _parse_gemini_parts(
        self,
        data: Dict[str, Any],
        text_parts: List[str],
        tcalls: List[ToolCall],
        on_token: Optional[Callable[[str], None]] = None,
        *,
        thought_parts: Optional[List[str]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
    ) -> None:
        candidates = data.get("candidates") or []
        if not candidates:
            return
        parts = (candidates[0].get("content") or {}).get("parts") or []
        for part in parts:
            if "text" in part and part.get("thought"):
                t_chunk = str(part.get("text") or "")
                if t_chunk:
                    if thought_parts is not None:
                        thought_parts.append(t_chunk)
                    if on_thinking is not None:
                        on_thinking(t_chunk)
            elif "text" in part:
                chunk = str(part.get("text") or "")
                if chunk:
                    text_parts.append(chunk)
                    if on_token is not None:
                        on_token(chunk)
            elif "functionCall" in part:
                fc = part["functionCall"] or {}
                fn_name = str(fc.get("name", ""))
                raw_id = fc.get("id")
                tc_id = str(raw_id) if raw_id else f"gemini_{len(tcalls)}"
                args = self._parse_tool_args(fc.get("args") or {}, fn_name)
                tcalls.append(ToolCall(
                    id=tc_id,
                    name=fn_name,
                    arguments=args,
                    thought_signature=part.get("thoughtSignature"),
                ))

    @staticmethod
    def _gemini_finish_note(finish_reason: str, has_output: bool) -> str:
        if not finish_reason or finish_reason == "STOP":
            return ""
        if finish_reason == "MAX_TOKENS":
            return "\n\n[Ответ обрезан по лимиту max_tokens]"
        if not has_output:
            return f"[Ответ модели прерван: finishReason={finish_reason}]"
        return f"\n\n[Ответ завершён досрочно: finishReason={finish_reason}]"

    def _call_gemini(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload, headers = self._gemini_request(
            cfg, messages, tools, stream=False, thinking_override=thinking_override
        )
        data = self._post_json(url, payload, headers, cfg.timeout)

        text_parts: List[str] = []
        thought_parts: List[str] = []
        tcalls: List[ToolCall] = []
        self._parse_gemini_parts(data, text_parts, tcalls, thought_parts=thought_parts)

        candidates = data.get("candidates") or []
        finish_reason = str(candidates[0].get("finishReason") or "") if candidates else ""
        content = "".join(text_parts)
        note = self._gemini_finish_note(finish_reason, bool(content or tcalls))
        if note:
            content += note

        usage = data.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount", 0))
        cached_tok = int(usage.get("cachedContentTokenCount", 0))
        think_tok = int(usage.get("thoughtsTokenCount", 0))
        out_tok = int(usage.get("candidatesTokenCount", 0)) + think_tok
        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content=content,
            thinking="".join(thought_parts),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            thinking_tokens=think_tok,
            cost_usd=self._estimate_cost(cfg, in_tok, out_tok),
            raw=data,
        )

    def _call_gemini_stream(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        on_token: Callable[[str], None],
        *,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload, headers = self._gemini_request(
            cfg, messages, tools, stream=True, thinking_override=thinking_override
        )
        text_parts: List[str] = []
        thought_parts: List[str] = []
        tcalls: List[ToolCall] = []
        in_tok = 0
        out_tok = 0
        cached_tok = 0
        think_tok = 0
        finish_reason = ""

        with self._open_stream(url, payload, headers, cfg.timeout) as resp:
            for raw_line in self._iter_stream_lines(resp, cancel_event):
                self._check_cancel(cancel_event)
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    if text_parts or thought_parts or tcalls:
                        break
                    raise
                if chunk.get("error"):
                    err_obj = chunk["error"]
                    msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                    code = int(err_obj.get("code", 503)) if isinstance(err_obj, dict) and str(err_obj.get("code", "")).isdigit() else 503
                    raise _ProviderHTTPError(code, f"SSE error: {msg}")
                self._parse_gemini_parts(
                    chunk,
                    text_parts,
                    tcalls,
                    on_token=on_token,
                    thought_parts=thought_parts,
                    on_thinking=on_thinking,
                )
                candidates = chunk.get("candidates") or []
                if candidates and candidates[0].get("finishReason"):
                    finish_reason = str(candidates[0]["finishReason"])
                if isinstance(chunk.get("usageMetadata"), dict):
                    usage = chunk["usageMetadata"]
                    in_tok = int(usage.get("promptTokenCount", in_tok))
                    cached_tok = int(usage.get("cachedContentTokenCount", 0)) or cached_tok
                    think_tok = int(usage.get("thoughtsTokenCount", 0)) or think_tok
                    out_tok = (
                        int(usage.get("candidatesTokenCount", 0))
                        + int(usage.get("thoughtsTokenCount", 0))
                    ) or out_tok

        content = "".join(text_parts)
        note = self._gemini_finish_note(finish_reason, bool(content or tcalls))
        if note:
            content += note
            on_token(note)

        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content=content,
            thinking="".join(thought_parts),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            thinking_tokens=think_tok,
            cost_usd=self._estimate_cost(cfg, in_tok, out_tok),
        )

    def _ollama_request(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        *,
        stream: bool,
        thinking_override: Optional[str] = None,
    ) -> tuple[str, Dict[str, Any]]:
        base = (cfg.base_url or "http://localhost:11434").rstrip('/')
        url = f"{base}/api/chat"
        payload: Dict[str, Any] = {
            "model": cfg.model,
            "stream": stream,
            "options": {
                "temperature": cfg.temperature,
                "num_predict": cfg.max_tokens,
            },
            "messages": [self._to_ollama_msg(m) for m in messages],
        }
        tl = self._effective_thinking_level(cfg, thinking_override)
        if tl == "off":
            payload["think"] = False
        elif tl in ("low", "medium", "high"):
            payload["think"] = True
        if tools:
            payload["tools"] = tools
        return url, payload

    def _call_ollama(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload = self._ollama_request(
            cfg, messages, tools, stream=False, thinking_override=thinking_override
        )
        data = self._post_json(url, payload, {}, cfg.timeout)
        if data.get("error"):
            raise _ProviderHTTPError(502, f"Ollama error: {data['error']}")
        msg = data.get("message", {})
        tcalls: List[ToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function", {})
            fn_name = str(fn.get("name", ""))
            args = self._parse_tool_args(fn.get("arguments") or {}, fn_name)
            tcalls.append(ToolCall(id=f"ollama_{idx}", name=fn_name, arguments=args))

        in_tok = int(data.get("prompt_eval_count", 0))
        out_tok = int(data.get("eval_count", 0))
        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content=msg.get("content") or "",
            thinking=str(msg.get("thinking") or ""),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=0.0,
            raw=data,
        )

    def _call_ollama_stream(
        self,
        cfg: ModelConfig,
        messages: List[LLMMessage],
        tools: Optional[List[Dict[str, Any]]],
        on_token: Callable[[str], None],
        *,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        url, payload = self._ollama_request(
            cfg, messages, tools, stream=True, thinking_override=thinking_override
        )
        content_parts: List[str] = []
        thought_parts: List[str] = []
        tcalls: List[ToolCall] = []
        in_tok = 0
        out_tok = 0

        with self._open_stream(url, payload, {}, cfg.timeout) as resp:
            for raw_line in self._iter_stream_lines(resp, cancel_event):
                self._check_cancel(cancel_event)
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("error"):
                    raise _ProviderHTTPError(502, f"Ollama error: {obj['error']}")
                msg = obj.get("message") or {}
                t_chunk = msg.get("thinking") or ""
                if t_chunk:
                    t_str = str(t_chunk)
                    thought_parts.append(t_str)
                    if on_thinking is not None:
                        on_thinking(t_str)
                chunk = msg.get("content") or ""
                if chunk:
                    content_parts.append(chunk)
                    on_token(chunk)
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function", {})
                    fn_name = str(fn.get("name", ""))
                    args = self._parse_tool_args(fn.get("arguments") or {}, fn_name)
                    tcalls.append(ToolCall(id=f"ollama_{len(tcalls)}", name=fn_name, arguments=args))
                if obj.get("done"):
                    in_tok = int(obj.get("prompt_eval_count", in_tok))
                    out_tok = int(obj.get("eval_count", out_tok))
                    break

        return LLMResponse(
            model_name=cfg.name,
            provider=cfg.provider,
            model=cfg.model,
            content="".join(content_parts),
            thinking="".join(thought_parts),
            tool_calls=tcalls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=0.0,
        )

    @staticmethod
    def _to_openai_msg(m: LLMMessage) -> Dict[str, Any]:
        if m.images and m.role == "user":
            parts: List[Dict[str, Any]] = []
            if m.content:
                parts.append({"type": "text", "text": m.content})
            for img in m.images:
                if img.get("data"):
                    mime = img.get("mime_type", "image/png")
                    parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{img['data']}"},
                    })
            content_val: Any = parts
        else:
            content_val = m.content
        payload: Dict[str, Any] = {"role": m.role, "content": content_val}
        if m.role == "tool" and m.tool_call_id:
            payload["tool_call_id"] = m.tool_call_id
        if m.name and m.role != "tool":
            payload["name"] = m.name
        if m.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    },
                }
                for tc in m.tool_calls
            ]
        return payload

    @staticmethod
    def _to_ollama_msg(m: LLMMessage) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"role": m.role, "content": m.content}
        if m.images:
            imgs = [img.get("data", "") for img in m.images if img.get("data")]
            if imgs:
                payload["images"] = imgs
        if m.role == "tool" and m.name:
            payload["tool_name"] = m.name
        if m.tool_calls:
            payload["tool_calls"] = [
                {"function": {"name": tc.name, "arguments": tc.arguments}}
                for tc in m.tool_calls
            ]
        return payload