"""Адаптер Anthropic Messages API (sync и SSE stream, Prompt Caching, Extended Thinking)."""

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
from vazir.core.config import ANTHROPIC_THINKING_BUDGETS, ModelConfig


def append_anthropic_user_block(anthropic_msgs: List[Dict[str, Any]], block: Dict[str, Any]) -> None:
    if anthropic_msgs and anthropic_msgs[-1]["role"] == "user":
        prev_content = anthropic_msgs[-1]["content"]
        if isinstance(prev_content, list):
            prev_content.append(block)
        else:
            anthropic_msgs[-1]["content"] = [{"type": "text", "text": str(prev_content)}, block]
    else:
        anthropic_msgs.append({"role": "user", "content": [block]})


def build_anthropic_request(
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

    base = (cfg.base_url or "https://api.anthropic.com/v1").rstrip("/")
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
            append_anthropic_user_block(anthropic_msgs, block)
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
                    append_anthropic_user_block(anthropic_msgs, {"type": "text", "text": m.content})
                for img in m.images:
                    if img.get("data"):
                        append_anthropic_user_block(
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
                append_anthropic_user_block(anthropic_msgs, {"type": "text", "text": m.content})
            else:
                anthropic_msgs.append({"role": "user", "content": m.content})

    payload: Dict[str, Any] = {
        "model": cfg.model,
        "max_tokens": cfg.max_tokens,
        "temperature": cfg.temperature,
        "messages": anthropic_msgs,
        "stream": stream,
    }
    tl = router._effective_thinking_level(cfg, thinking_override)
    if tl in ANTHROPIC_THINKING_BUDGETS:
        budget = ANTHROPIC_THINKING_BUDGETS[tl]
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


def call_anthropic(
    router: Any,
    cfg: ModelConfig,
    messages: List[LLMMessage],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    thinking_override: Optional[str] = None,
) -> LLMResponse:
    url, payload, headers = build_anthropic_request(
        router, cfg, messages, tools, stream=False, thinking_override=thinking_override
    )
    data = router._post_json(url, payload, headers, cfg.timeout)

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
        cost_usd=router._estimate_cost(cfg, in_tok, out_tok),
        raw=data,
    )


def call_anthropic_stream(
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
    url, payload, headers = build_anthropic_request(
        router, cfg, messages, tools, stream=True, thinking_override=thinking_override
    )
    text_parts: List[str] = []
    thought_parts: List[str] = []
    tool_blocks: Dict[int, Dict[str, Any]] = {}
    in_tok = 0
    out_tok = 0
    cached = 0
    stop_reason = ""

    with router._open_stream(url, payload, headers, cfg.timeout) as resp:
        for raw_line in router._iter_stream_lines(resp, cancel_event):
            router._check_cancel(cancel_event)
            line = raw_line.decode("utf-8", errors="replace").strip()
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
                raise ProviderHTTPError(503, f"SSE error: {msg}")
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
            args = router._parse_tool_args(
                "".join(entry["json_parts"]), entry["name"], truncated=(stop_reason == "max_tokens")
            )
        except TruncatedToolCallError as exc:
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
        cost_usd=router._estimate_cost(cfg, in_tok, out_tok),
    )
