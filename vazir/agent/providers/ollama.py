"""Адаптер локальной Ollama (/api/chat sync и NDJSON stream)."""

from __future__ import annotations

import json
import threading
from typing import Any, Callable, Dict, List, Optional

from vazir.agent.providers.types import LLMMessage, LLMResponse, ProviderHTTPError, ToolCall
from vazir.core.config import ModelConfig


def to_ollama_msg(m: LLMMessage) -> Dict[str, Any]:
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


def build_ollama_request(
    router: Any,
    cfg: ModelConfig,
    messages: List[LLMMessage],
    tools: Optional[List[Dict[str, Any]]],
    *,
    stream: bool,
    thinking_override: Optional[str] = None,
) -> tuple[str, Dict[str, Any]]:
    base = (cfg.base_url or "http://localhost:11434").rstrip("/")
    url = f"{base}/api/chat"
    payload: Dict[str, Any] = {
        "model": cfg.model,
        "stream": stream,
        "options": {
            "temperature": cfg.temperature,
            "num_predict": cfg.max_tokens,
        },
        "messages": [router._to_ollama_msg(m) for m in messages],
    }
    tl = router._effective_thinking_level(cfg, thinking_override)
    if tl == "off":
        payload["think"] = False
    elif tl in ("low", "medium", "high"):
        payload["think"] = True
    if tools:
        payload["tools"] = tools
    return url, payload


def call_ollama(
    router: Any,
    cfg: ModelConfig,
    messages: List[LLMMessage],
    tools: Optional[List[Dict[str, Any]]] = None,
    *,
    thinking_override: Optional[str] = None,
) -> LLMResponse:
    url, payload = build_ollama_request(
        router, cfg, messages, tools, stream=False, thinking_override=thinking_override
    )
    data = router._post_json(url, payload, {}, cfg.timeout)
    if data.get("error"):
        raise ProviderHTTPError(502, f"Ollama error: {data['error']}")
    msg = data.get("message", {})
    tcalls: List[ToolCall] = []
    for idx, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function", {})
        fn_name = str(fn.get("name", ""))
        args = router._parse_tool_args(fn.get("arguments") or {}, fn_name)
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


def call_ollama_stream(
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
    url, payload = build_ollama_request(
        router, cfg, messages, tools, stream=True, thinking_override=thinking_override
    )
    content_parts: List[str] = []
    thought_parts: List[str] = []
    tcalls: List[ToolCall] = []
    in_tok = 0
    out_tok = 0

    with router._open_stream(url, payload, {}, cfg.timeout) as resp:
        for raw_line in router._iter_stream_lines(resp, cancel_event):
            router._check_cancel(cancel_event)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("error"):
                raise ProviderHTTPError(502, f"Ollama error: {obj['error']}")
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
                args = router._parse_tool_args(fn.get("arguments") or {}, fn_name)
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
