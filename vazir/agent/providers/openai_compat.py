"""Адаптер OpenAI / OpenRouter (Chat Completions sync и SSE stream)."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional

from vazir.agent.providers.types import (
    LLMMessage,
    LLMResponse,
    ProviderHTTPError,
    ToolCall,
    TruncatedToolCallError,
)
from vazir.core.config import ModelConfig


def to_openai_msg(m: LLMMessage) -> Dict[str, Any]:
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


def build_openai_request(
    router: Any,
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

    base = (cfg.base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{base}/chat/completions"
    payload: Dict[str, Any] = {
        "model": cfg.model,
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "messages": [router._to_openai_msg(m) for m in messages],
        "stream": stream,
    }
    if stream and cfg.provider in ("openai", "openrouter"):
        payload["stream_options"] = {"include_usage": True}
    tl = router._effective_thinking_level(cfg, thinking_override)
    if tl in ("low", "medium", "high"):
        payload["reasoning_effort"] = tl
    if tools:
        payload["tools"] = tools
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return url, payload, headers


def call_openai_compat(
    router: Any,
    cfg: ModelConfig,
    messages: List[LLMMessage],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    thinking_override: Optional[str] = None,
) -> LLMResponse:
    url, payload, headers = build_openai_request(
        router, cfg, messages, tools, stream=False, thinking_override=thinking_override
    )
    data = router._post_json(url, payload, headers, cfg.timeout)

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
            args = router._parse_tool_args(
                fn.get("arguments", "{}"), fn_name, truncated=(finish_reason == "length")
            )
        except TruncatedToolCallError as exc:
            trunc_notes.append(f"[{exc} Разбей правку на меньшие шаги.]")
            continue
        tcalls.append(ToolCall(id=tc.get("id", f"call_{idx}"), name=fn_name, arguments=args))

    usage = data.get("usage", {})
    in_tok = int(usage.get("prompt_tokens", 0))
    out_tok = int(usage.get("completion_tokens", 0))
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
    think_tok = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0))
    cost_usd = router._estimate_cost(cfg, in_tok, out_tok)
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


def call_openai_compat_stream(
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
    url, payload, headers = build_openai_request(
        router, cfg, messages, tools, stream=True, thinking_override=thinking_override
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

    with router._open_stream(url, payload, headers, cfg.timeout) as resp:
        for raw_line in router._iter_stream_lines(resp, cancel_event):
            router._check_cancel(cancel_event)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            chunk = json.loads(data_str)
            if chunk.get("error"):
                err_obj = chunk["error"]
                msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                raise ProviderHTTPError(503, f"SSE error: {msg}")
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
            args = router._parse_tool_args(
                "".join(entry["args"]), entry["name"], truncated=(finish_reason == "length")
            )
        except TruncatedToolCallError as exc:
            t_note = f"\n\n[{exc} Разбей правку на меньшие шаги.]"
            content_parts.append(t_note)
            on_token(t_note)
            continue
        tcalls.append(ToolCall(id=entry["id"], name=entry["name"], arguments=args))
    cost_usd = router._estimate_cost(cfg, in_tok, out_tok)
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
