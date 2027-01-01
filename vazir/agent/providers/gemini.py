"""Адаптер Google Gemini API (sync и SSE stream, thinkingConfig, thoughtSignature)."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional

from vazir.agent.providers.types import LLMMessage, LLMResponse, ProviderHTTPError, ToolCall
from vazir.core.config import GEMINI_THINKING_BUDGETS, ModelConfig

_GEMINI_DROP_SCHEMA_KEYS = frozenset({
    "default", "additionalProperties", "$schema", "title", "$defs", "definitions", "examples",
})


def _is_gemini_legacy_budget_model(model_name: str) -> bool:
    m = model_name.lower().removeprefix("models/")
    return m.startswith(("gemini-2.5", "gemini-2.0"))


def _gemini_supports_minimal(model_name: str) -> bool:
    m = model_name.lower().removeprefix("models/")
    return "flash-lite" in m or m.startswith("gemini-3.6-flash") or "helium" in m


def _gemini_ignores_temperature(model_name: str) -> bool:
    m = model_name.lower().removeprefix("models/")
    return "helium" in m


def build_gemini_thinking_config(model_name: str, level: str, *, include_thoughts: bool = True) -> Dict[str, Any]:
    """Собирает thinkingConfig по правилам Gemini 2.5 (thinkingBudget) vs Gemini 3/4/Helium (thinkingLevel)."""
    if _is_gemini_legacy_budget_model(model_name):
        if level == "auto":
            return {"includeThoughts": True} if include_thoughts else {}
        budget = GEMINI_THINKING_BUDGETS.get(level, -1)
        cfg: Dict[str, Any] = {"thinkingBudget": budget}
        if budget != 0 and include_thoughts:
            cfg["includeThoughts"] = True
        return cfg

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


def sanitize_gemini_schema(schema: Any, *, is_root: bool = False) -> Optional[Dict[str, Any]]:
    if not isinstance(schema, dict):
        return None
    cleaned: Dict[str, Any] = {}
    for k, v in schema.items():
        if k in _GEMINI_DROP_SCHEMA_KEYS:
            continue
        if k == "properties" and isinstance(v, dict):
            sub_props: Dict[str, Any] = {}
            for pk, pv in v.items():
                sub = sanitize_gemini_schema(pv, is_root=False)
                if sub is not None:
                    sub_props[pk] = sub
            if sub_props:
                cleaned["properties"] = sub_props
        elif k == "items" and isinstance(v, dict):
            sub_items = sanitize_gemini_schema(v, is_root=False)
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


def build_gemini_request(
    router: Any,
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

    base = (cfg.base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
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

    gen_cfg: Dict[str, Any] = {"maxOutputTokens": cfg.max_tokens}
    if not _gemini_ignores_temperature(cfg.model):
        gen_cfg["temperature"] = cfg.temperature
    tl = router._effective_thinking_level(cfg, thinking_override)
    include_thoughts = thinking_override != "off"
    thinking_cfg = build_gemini_thinking_config(cfg.model, tl, include_thoughts=include_thoughts)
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
            sanitized_params = sanitize_gemini_schema(fn.get("parameters"), is_root=True)
            if sanitized_params:
                decl["parameters"] = sanitized_params
            decls.append(decl)
        if decls:
            payload["tools"] = [{"functionDeclarations": decls}]

    return url, payload, {"x-goog-api-key": api_key}


def parse_gemini_parts(
    router: Any,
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
            args = router._parse_tool_args(fc.get("args") or {}, fn_name)
            tcalls.append(ToolCall(
                id=tc_id,
                name=fn_name,
                arguments=args,
                thought_signature=part.get("thoughtSignature"),
            ))


def gemini_finish_note(finish_reason: str, has_output: bool) -> str:
    if not finish_reason or finish_reason == "STOP":
        return ""
    if finish_reason == "MAX_TOKENS":
        return "\n\n[Ответ обрезан по лимиту max_tokens]"
    if not has_output:
        return f"[Ответ модели прерван: finishReason={finish_reason}]"
    return f"\n\n[Ответ завершён досрочно: finishReason={finish_reason}]"


def call_gemini(
    router: Any,
    cfg: ModelConfig,
    messages: List[LLMMessage],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    thinking_override: Optional[str] = None,
) -> LLMResponse:
    url, payload, headers = build_gemini_request(
        router, cfg, messages, tools, stream=False, thinking_override=thinking_override
    )
    data = router._post_json(url, payload, headers, cfg.timeout)

    text_parts: List[str] = []
    thought_parts: List[str] = []
    tcalls: List[ToolCall] = []
    parse_gemini_parts(router, data, text_parts, tcalls, thought_parts=thought_parts)

    candidates = data.get("candidates") or []
    finish_reason = str(candidates[0].get("finishReason") or "") if candidates else ""
    content = "".join(text_parts)
    note = gemini_finish_note(finish_reason, bool(content or tcalls))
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
        cost_usd=router._estimate_cost(cfg, in_tok, out_tok),
        raw=data,
    )


def call_gemini_stream(
    router: Any,
    cfg: ModelConfig,
    messages: List[LLMMessage],
    tools: Optional[List[Dict[str, Any]]],
    on_token: Callable[[str], None],
    *,
    on_thinking: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    thinking_override: Optional[str] = None,
) -> LLMResponse:
    url, payload, headers = build_gemini_request(
        router, cfg, messages, tools, stream=True, thinking_override=thinking_override
    )
    text_parts: List[str] = []
    thought_parts: List[str] = []
    tcalls: List[ToolCall] = []
    in_tok = 0
    out_tok = 0
    cached_tok = 0
    think_tok = 0
    finish_reason = ""

    with router._open_stream(url, payload, headers, cfg.timeout) as resp:
        for raw_line in router._iter_stream_lines(resp, cancel_event):
            router._check_cancel(cancel_event)
            line = raw_line.decode("utf-8", errors="replace").strip()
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
                raise ProviderHTTPError(code, f"SSE error: {msg}")
            parse_gemini_parts(
                router,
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
    note = gemini_finish_note(finish_reason, bool(content or tcalls))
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
        cost_usd=router._estimate_cost(cfg, in_tok, out_tok),
    )
