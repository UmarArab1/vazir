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
from typing import Any, Callable, Dict, List, Optional, Tuple

from vazir.agent.providers.anthropic import (
    append_anthropic_user_block,
    build_anthropic_request,
    call_anthropic,
    call_anthropic_stream,
)
from vazir.agent.providers.gemini import (
    _gemini_ignores_temperature,
    _gemini_supports_minimal,
    _is_gemini_legacy_budget_model,
    build_gemini_request,
    build_gemini_thinking_config,
    call_gemini,
    call_gemini_stream,
    gemini_finish_note,
    parse_gemini_parts,
    sanitize_gemini_schema,
)
from vazir.agent.providers.http_pool import open_keepalive_stream
from vazir.agent.providers.ollama import (
    build_ollama_request,
    call_ollama,
    call_ollama_stream,
    to_ollama_msg,
)
from vazir.agent.providers.openai_compat import (
    build_openai_request,
    call_openai_compat,
    call_openai_compat_stream,
    to_openai_msg,
)
from vazir.agent.providers.types import (
    LLMMessage,
    LLMResponse,
    ProviderHTTPError as _ProviderHTTPError,
    RouterError,
    TaskCancelled,
    ToolCall,
    TruncatedToolCallError as _TruncatedToolCallError,
    estimate_cost,
    parse_tool_args,
)
from vazir.core.config import (
    DEFAULT_COOLDOWN_SEC,
    DEFAULT_SUMMARY_SYSTEM_PROMPT,
    DEFAULT_SUMMARY_USER_PREFIX,
    MODEL_SELECTION_MODES,
    THINKING_LEVELS,
    ModelConfig,
)

_build_gemini_thinking_config = build_gemini_thinking_config

__all__ = [
    "LLMMessage",
    "LLMResponse",
    "ModelRouter",
    "RouterError",
    "TaskCancelled",
    "ToolCall",
    "_ProviderHTTPError",
    "_TruncatedToolCallError",
    "_build_gemini_thinking_config",
    "_gemini_ignores_temperature",
    "_gemini_supports_minimal",
    "_is_gemini_legacy_budget_model",
]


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

    def available_models(
        self,
        *,
        tier_override: Optional[str] = None,
        model_override: Optional[str] = None,
        selection_mode_override: Optional[str] = None,
    ) -> List[ModelConfig]:
        """Возвращает включённые модели в порядке приоритета, для которых есть ключ API."""
        ready: List[ModelConfig] = []
        for cfg in self.models:
            if not cfg.enabled:
                continue
            if cfg.provider == "ollama" or not cfg.api_key_env or cfg.resolve_api_key():
                ready.append(cfg)
        ready.sort(key=lambda c: c.priority)

        if model_override:
            q_low = model_override.strip().lower()
            pinned = [
                cfg for cfg in ready
                if cfg.name.lower() == q_low or cfg.model.lower() == q_low
            ]
            if pinned:
                if not self.allow_fallback:
                    return pinned
                rest = [cfg for cfg in ready if cfg not in pinned]
                return pinned + self._apply_cooldown_order(rest)

        if tier_override in ("primary", "fast"):
            matched = [cfg for cfg in ready if cfg.tier == tier_override]
            rest = [cfg for cfg in ready if cfg.tier != tier_override]
            ordered = matched if (matched and not self.allow_fallback) else (matched + rest)
            return self._apply_cooldown_order(ordered)

        eff_mode = (selection_mode_override or "").strip().lower() or self.selection_mode
        if selection_mode_override and eff_mode in ("auto", "smart", "primary", "fast"):
            if eff_mode == "primary":
                primary = [cfg for cfg in ready if cfg.tier == "primary"]
                rest = [cfg for cfg in ready if cfg.tier != "primary"]
                ordered = primary if (primary and not self.allow_fallback) else (primary + rest)
                return self._apply_cooldown_order(ordered)
            if eff_mode == "fast":
                fast = [cfg for cfg in ready if cfg.tier == "fast"]
                rest = [cfg for cfg in ready if cfg.tier != "fast"]
                ordered = fast if (fast and not self.allow_fallback) else (fast + rest)
                return self._apply_cooldown_order(ordered)
            return self._apply_cooldown_order(ready)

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

        if eff_mode == "primary":
            primary = [cfg for cfg in ready if cfg.tier == "primary"]
            rest = [cfg for cfg in ready if cfg.tier != "primary"]
            ordered = primary if (primary and not self.allow_fallback) else (primary + rest)
            return self._apply_cooldown_order(ordered)
        if eff_mode == "fast":
            fast = [cfg for cfg in ready if cfg.tier == "fast"]
            rest = [cfg for cfg in ready if cfg.tier != "fast"]
            ordered = fast if (fast and not self.allow_fallback) else (fast + rest)
            return self._apply_cooldown_order(ordered)
        return self._apply_cooldown_order(ready)

    def next_model_info(
        self,
        *,
        tier_override: Optional[str] = None,
        model_override: Optional[str] = None,
        selection_mode_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Возвращает сведения о модели, которая реально ответит следующей (с учётом cooldown)."""
        cands = self.available_models(
            tier_override=tier_override,
            model_override=model_override,
            selection_mode_override=selection_mode_override,
        )
        if not cands:
            return {"name": "", "model": "нет модели", "provider": "", "tier": "", "cooled": False}
        first = cands[0]
        return {
            "name": first.name,
            "model": first.model,
            "provider": first.provider,
            "tier": first.tier,
            "cooled": self.is_cooled_down(first.name),
        }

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
        abort_fn = getattr(resp, "abort", None)
        if callable(abort_fn):
            try:
                abort_fn()
                return
            except Exception:
                pass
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
        tier_override: Optional[str] = None,
        model_override: Optional[str] = None,
        selection_mode_override: Optional[str] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        errors: List[str] = []
        candidates = self.available_models(
            tier_override=tier_override,
            model_override=model_override,
            selection_mode_override=selection_mode_override,
        )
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
                    lambda c=cfg: self._call_provider(c, messages, tools, thinking_override=thinking_override),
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
        tier_override: Optional[str] = None,
        model_override: Optional[str] = None,
        selection_mode_override: Optional[str] = None,
        thinking_override: Optional[str] = None,
    ) -> LLMResponse:
        """Выполняет запрос с потоковым выводом токенов (или делегирует переопределённому chat)."""
        if on_token is None and on_thinking is None:
            if type(self).chat is not ModelRouter.chat:
                self._check_cancel(cancel_event)
                return self.chat(messages, tools)
            return self.chat(
                messages,
                tools,
                cancel_event=cancel_event,
                tier_override=tier_override,
                model_override=model_override,
                selection_mode_override=selection_mode_override,
                thinking_override=thinking_override,
            )

        if type(self).chat is not ModelRouter.chat and type(self).chat_stream is ModelRouter.chat_stream:
            self._check_cancel(cancel_event)
            resp = self.chat(messages, tools)
            if resp.thinking and on_thinking is not None:
                on_thinking(resp.thinking)
            if resp.content and on_token is not None:
                on_token(resp.content)
            return resp

        errors: List[str] = []
        candidates = self.available_models(
            tier_override=tier_override,
            model_override=model_override,
            selection_mode_override=selection_mode_override,
        )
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
                        c, messages, tools, cb, on_thinking=tcb, cancel_event=cancel_event, thinking_override=thinking_override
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
                cfg, messages, tools, on_token,
                on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override,
            )
        if cfg.provider == "anthropic":
            return self._call_anthropic_stream(
                cfg, messages, tools, on_token,
                on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override,
            )
        if cfg.provider == "gemini":
            return self._call_gemini_stream(
                cfg, messages, tools, on_token,
                on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override,
            )
        if cfg.provider == "ollama":
            return self._call_ollama_stream(
                cfg, messages, tools, on_token,
                on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override,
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
        try:
            return open_keepalive_stream(url, payload, headers, timeout)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace").strip()
            except OSError:
                pass
            detail = f": {body[:300]}" if body else ""
            ra = cls._parse_retry_after(e.headers.get("Retry-After") if e.headers else None)
            raise _ProviderHTTPError(e.code, f"HTTP {e.code} {e.reason}{detail}", retry_after=ra) from e

    @classmethod
    def _post_json(cls, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: int) -> Dict[str, Any]:
        with cls._open_stream(url, payload, headers, timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    @staticmethod
    def _estimate_cost(cfg: ModelConfig, in_tok: int, out_tok: int) -> float:
        return estimate_cost(cfg, in_tok, out_tok)

    @staticmethod
    def _parse_tool_args(raw_args: Any, tool_name: str, *, truncated: bool = False) -> Dict[str, Any]:
        return parse_tool_args(raw_args, tool_name, truncated=truncated)

    def _openai_request(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], *, stream: bool, thinking_override: Optional[str] = None):
        return build_openai_request(self, cfg, messages, tools, stream=stream, thinking_override=thinking_override)

    def _call_openai_compat(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]] = None, *, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_openai_compat(self, cfg, messages, tools, thinking_override=thinking_override)

    def _call_openai_compat_stream(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], on_token: Callable[[str], None], *, on_thinking: Optional[Callable[[str], None]] = None, cancel_event: Optional[threading.Event] = None, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_openai_compat_stream(self, cfg, messages, tools, on_token, on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override)

    @staticmethod
    def _append_anthropic_user_block(anthropic_msgs: List[Dict[str, Any]], block: Dict[str, Any]) -> None:
        append_anthropic_user_block(anthropic_msgs, block)

    def _anthropic_request(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], *, stream: bool, thinking_override: Optional[str] = None):
        return build_anthropic_request(self, cfg, messages, tools, stream=stream, thinking_override=thinking_override)

    def _call_anthropic(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]] = None, *, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_anthropic(self, cfg, messages, tools, thinking_override=thinking_override)

    def _call_anthropic_stream(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], on_token: Callable[[str], None], *, on_thinking: Optional[Callable[[str], None]] = None, cancel_event: Optional[threading.Event] = None, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_anthropic_stream(self, cfg, messages, tools, on_token, on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override)

    @classmethod
    def _sanitize_gemini_schema(cls, schema: Any, *, is_root: bool = False) -> Optional[Dict[str, Any]]:
        return sanitize_gemini_schema(schema, is_root=is_root)

    def _gemini_request(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], *, stream: bool, thinking_override: Optional[str] = None):
        return build_gemini_request(self, cfg, messages, tools, stream=stream, thinking_override=thinking_override)

    def _parse_gemini_parts(self, data: Dict[str, Any], text_parts: List[str], tcalls: List[ToolCall], on_token: Optional[Callable[[str], None]] = None, *, thought_parts: Optional[List[str]] = None, on_thinking: Optional[Callable[[str], None]] = None) -> None:
        parse_gemini_parts(self, data, text_parts, tcalls, on_token=on_token, thought_parts=thought_parts, on_thinking=on_thinking)

    @staticmethod
    def _gemini_finish_note(finish_reason: str, has_output: bool) -> str:
        return gemini_finish_note(finish_reason, has_output)

    def _call_gemini(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]] = None, *, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_gemini(self, cfg, messages, tools, thinking_override=thinking_override)

    def _call_gemini_stream(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], on_token: Callable[[str], None], *, on_thinking: Optional[Callable[[str], None]] = None, cancel_event: Optional[threading.Event] = None, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_gemini_stream(self, cfg, messages, tools, on_token, on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override)

    def _ollama_request(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], *, stream: bool, thinking_override: Optional[str] = None):
        return build_ollama_request(self, cfg, messages, tools, stream=stream, thinking_override=thinking_override)

    def _call_ollama(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]] = None, *, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_ollama(self, cfg, messages, tools, thinking_override=thinking_override)

    def _call_ollama_stream(self, cfg: ModelConfig, messages: List[LLMMessage], tools: Optional[List[Dict[str, Any]]], on_token: Callable[[str], None], *, on_thinking: Optional[Callable[[str], None]] = None, cancel_event: Optional[threading.Event] = None, thinking_override: Optional[str] = None) -> LLMResponse:
        return call_ollama_stream(self, cfg, messages, tools, on_token, on_thinking=on_thinking, cancel_event=cancel_event, thinking_override=thinking_override)

    @staticmethod
    def _to_openai_msg(m: LLMMessage) -> Dict[str, Any]:
        return to_openai_msg(m)

    @staticmethod
    def _to_ollama_msg(m: LLMMessage) -> Dict[str, Any]:
        return to_ollama_msg(m)
