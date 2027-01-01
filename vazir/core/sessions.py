"""Управление сохранёнными сессиями для TUI-панели и команд /sessions, /new, /load."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from vazir.core.config import _atomic_write_text, user_config_dir

if TYPE_CHECKING:
    from vazir.agent.loop import AgentState
    from vazir.agent.router import ModelRouter
    from vazir.core.config import VazirConfig


@dataclass
class SessionRecord:
    """Сериализуемое состояние диалога и метаданных сессии."""

    id: str
    title: str = "Новая сессия"
    created_at: str = ""
    updated_at: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    modified_files: List[str] = field(default_factory=list)
    undo_stack: List[str] = field(default_factory=list)
    undo_files: Dict[str, List[str]] = field(default_factory=dict)
    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cached_tokens: int = 0
    total_thinking_tokens: int = 0
    cost_by_model: Dict[str, float] = field(default_factory=dict)
    total_steps: int = 0
    selection_mode: str = "auto"
    active_model: Optional[str] = None
    prompt_mode: str = "default"
    thinking_level: str = "auto"
    plan_mode: bool = False
    plan_items: List[Dict[str, str]] = field(default_factory=list)


def extract_user_prompt_text(raw: str) -> str:
    """Извлекает исходный запрос пользователя без служебных блоков автоконтекста и @файлов."""
    text = raw.split("\n\n[ATTACHED FILE:", 1)[0]
    if "[USER TASK]\n" in text:
        text = text.split("[USER TASK]\n", 1)[1]
    elif text.startswith("[AUTO CONTEXT MAP"):
        lines_after = text.splitlines()
        idx = 1
        while idx < len(lines_after):
            ln = lines_after[idx].strip()
            if (
                not ln
                or ln.startswith(("PROJECT CODE MAP:", "├──", "└──", "│", "..."))
                or ln.endswith("/")
            ):
                idx += 1
                continue
            break
        text = "\n".join(lines_after[idx:])
    return text.strip()


def state_to_session(
    rec: SessionRecord,
    state: "AgentState",
    router: "ModelRouter",
    cfg: "VazirConfig",
) -> SessionRecord:
    serialized: List[Dict[str, Any]] = []
    for m in state.messages:
        item: Dict[str, Any] = {"role": m.role, "content": m.content}
        if m.tool_call_id:
            item["tool_call_id"] = m.tool_call_id
        if m.name:
            item["name"] = m.name
        if m.tool_calls:
            item["tool_calls"] = [
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                    "thought_signature": tc.thought_signature,
                }
                for tc in m.tool_calls
            ]
        if m.images:
            item["images"] = [
                {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
                for im in m.images[:4]
                if isinstance(im, dict) and im.get("data")
            ]
        serialized.append(item)

    first_user = next((m.content for m in state.messages if m.role == "user" and m.content.strip()), "")
    if first_user:
        title_src = extract_user_prompt_text(first_user)
        first_line = next((ln.strip() for ln in title_src.splitlines() if ln.strip()), "")
        clean = first_line or title_src
        rec.title = (clean[:32] + "...") if len(clean) > 32 else clean
    rec.messages = serialized
    rec.modified_files = list(state.modified_files)
    rec.undo_stack = list(state.undo_stack)
    rec.undo_files = dict(state.undo_files)
    rec.total_cost_usd = state.total_cost_usd
    rec.total_input_tokens = state.total_input_tokens
    rec.total_output_tokens = state.total_output_tokens
    rec.total_cached_tokens = state.total_cached_tokens
    rec.total_thinking_tokens = state.total_thinking_tokens
    rec.cost_by_model = dict(state.cost_by_model)
    rec.total_steps = state.total_steps or len(state.steps)
    rec.selection_mode = router.selection_mode
    rec.active_model = router.active_model
    rec.prompt_mode = state.prompt_mode or cfg.prompts.active_prompt
    rec.thinking_level = state.thinking_level or router.thinking_level
    rec.plan_mode = state.plan_mode
    rec.plan_items = list(state.plan_items)
    return rec


def session_to_state(rec: SessionRecord, system_prompt: str) -> "AgentState":
    from vazir.agent.loop import AgentState
    from vazir.agent.router import LLMMessage, ToolCall

    messages: List[LLMMessage] = []
    for raw in rec.messages:
        tcalls = [
            ToolCall(
                id=str(tc.get("id", "")),
                name=str(tc.get("name", "")),
                arguments=dict(tc.get("arguments") or {}),
                thought_signature=tc.get("thought_signature"),
            )
            for tc in (raw.get("tool_calls") or [])
        ]
        imgs = [
            {"mime_type": str(im.get("mime_type", "image/png")), "data": str(im.get("data", ""))}
            for im in (raw.get("images") or [])[:4]
            if isinstance(im, dict) and im.get("data")
        ]
        messages.append(LLMMessage(
            role=str(raw.get("role", "user")),
            content=str(raw.get("content", "")),
            tool_calls=tcalls,
            tool_call_id=raw.get("tool_call_id"),
            name=raw.get("name"),
            images=imgs,
        ))
    if not messages or messages[0].role != "system":
        messages.insert(0, LLMMessage(role="system", content=system_prompt))
    return AgentState(
        messages=messages,
        modified_files=list(rec.modified_files),
        undo_stack=list(rec.undo_stack),
        undo_files=dict(rec.undo_files),
        prompt_mode=rec.prompt_mode or "default",
        thinking_level=rec.thinking_level or "auto",
        plan_mode=bool(rec.plan_mode),
        plan_items=list(rec.plan_items),
        total_cost_usd=rec.total_cost_usd,
        total_input_tokens=rec.total_input_tokens,
        total_output_tokens=rec.total_output_tokens,
        total_cached_tokens=rec.total_cached_tokens,
        total_thinking_tokens=rec.total_thinking_tokens,
        cost_by_model=dict(rec.cost_by_model),
        total_steps=rec.total_steps,
    )


def session_to_markdown(rec: SessionRecord) -> str:
    """Форматирует сохранённую сессию в читаемый Markdown-отчёт."""
    lines = [f"# Сессия: {rec.title or rec.id}", ""]
    if rec.created_at or rec.updated_at:
        lines.append(f"- ID: `{rec.id}` | Обновлена: `{rec.updated_at or rec.created_at}`")
    lines.append(
        f"- Модель: `{rec.active_model or rec.selection_mode}` | Шаги: {rec.total_steps} | "
        f"Токены: ↑{rec.total_input_tokens} ↓{rec.total_output_tokens} | Стоимость: `${rec.total_cost_usd:.4f}`"
    )
    lines.append("")
    for m in rec.messages:
        role = m.get("role", "")
        content = str(m.get("content", "") or "")
        if role == "user":
            txt = extract_user_prompt_text(content)
            if not txt or txt.startswith("Verification failed."):
                continue
            lines.extend(["## Вы", "", txt, ""])
        elif role == "assistant":
            if content.strip():
                lines.extend(["## vazir", "", content.strip(), ""])
            elif m.get("tool_calls"):
                calls = ", ".join(str(tc.get("name", "")) for tc in (m.get("tool_calls") or []))
                lines.append(f"> Вызов инструментов: `{calls}`")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


class SessionManager:
    """Хранит сессии конкретного проекта в пользовательском каталоге ~/.config/vazir/sessions."""

    def __init__(self, project_root: Path, base_dir: Optional[Path] = None) -> None:
        self.project_root = project_root.resolve()
        digest = hashlib.sha1(str(self.project_root).encode('utf-8')).hexdigest()[:10]
        slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in self.project_root.name)
        root_dir = base_dir or (user_config_dir() / "sessions")
        self.dir = root_dir / f"{slug or 'proj'}_{digest}"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _path_for(self, session_id: str) -> Path:
        clean = "".join(ch for ch in session_id if ch.isalnum() or ch in ("-", "_"))
        return self.dir / f"{clean or 'session'}.json"

    def create_session(
        self,
        title: str = "Новая сессия",
        *,
        selection_mode: str = "auto",
        active_model: Optional[str] = None,
        prompt_mode: str = "default",
    ) -> SessionRecord:
        now = datetime.now()
        sid = now.strftime("%Y%m%d_%H%M%S_%f")
        iso = now.isoformat(timespec="seconds")
        rec = SessionRecord(
            id=sid,
            title=title,
            created_at=iso,
            updated_at=iso,
            selection_mode=selection_mode,
            active_model=active_model,
            prompt_mode=prompt_mode,
        )
        self.save(rec)
        return rec

    def save(self, rec: SessionRecord) -> Path:
        rec.updated_at = datetime.now().isoformat(timespec="seconds")
        path = self._path_for(rec.id)
        payload = {
            "id": rec.id,
            "title": rec.title,
            "created_at": rec.created_at,
            "updated_at": rec.updated_at,
            "messages": rec.messages,
            "modified_files": rec.modified_files,
            "undo_stack": rec.undo_stack,
            "undo_files": rec.undo_files,
            "total_cost_usd": rec.total_cost_usd,
            "total_input_tokens": rec.total_input_tokens,
            "total_output_tokens": rec.total_output_tokens,
            "total_cached_tokens": rec.total_cached_tokens,
            "total_thinking_tokens": rec.total_thinking_tokens,
            "cost_by_model": rec.cost_by_model,
            "total_steps": rec.total_steps,
            "selection_mode": rec.selection_mode,
            "active_model": rec.active_model,
            "prompt_mode": rec.prompt_mode,
            "thinking_level": rec.thinking_level,
            "plan_mode": rec.plan_mode,
            "plan_items": rec.plan_items,
        }
        _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))
        return path

    def load(self, session_id: str) -> Optional[SessionRecord]:
        path = self._path_for(session_id)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        return SessionRecord(
            id=str(raw.get("id", session_id)),
            title=str(raw.get("title", "Сессия")),
            created_at=str(raw.get("created_at", "")),
            updated_at=str(raw.get("updated_at", "")),
            messages=list(raw.get("messages") or []),
            modified_files=list(raw.get("modified_files") or []),
            undo_stack=list(raw.get("undo_stack") or []),
            undo_files=dict(raw.get("undo_files") or {}),
            total_cost_usd=float(raw.get("total_cost_usd", 0.0)),
            total_input_tokens=int(raw.get("total_input_tokens", 0)),
            total_output_tokens=int(raw.get("total_output_tokens", 0)),
            total_cached_tokens=int(raw.get("total_cached_tokens", 0)),
            total_thinking_tokens=int(raw.get("total_thinking_tokens", 0)),
            cost_by_model={str(k): float(v) for k, v in (raw.get("cost_by_model") or {}).items()},
            total_steps=int(raw.get("total_steps", 0)),
            selection_mode=str(raw.get("selection_mode", "auto")),
            active_model=raw.get("active_model"),
            prompt_mode=str(raw.get("prompt_mode", "default")),
            thinking_level=str(raw.get("thinking_level", "auto")),
            plan_mode=bool(raw.get("plan_mode", False)),
            plan_items=list(raw.get("plan_items") or []),
        )

    def list_sessions(self) -> List[SessionRecord]:
        items: List[SessionRecord] = []
        for p in self.dir.glob("*.json"):
            rec = self.load(p.stem)
            if rec is not None:
                items.append(rec)
        items.sort(key=lambda r: r.updated_at or r.created_at or r.id, reverse=True)
        return items

    def delete(self, session_id: str) -> bool:
        path = self._path_for(session_id)
        if path.is_file():
            path.unlink()
            return True
        return False
