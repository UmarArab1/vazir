"""Управление сохранёнными сессиями для TUI-панели и команд /sessions, /new, /load."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from vazir.core.config import user_config_dir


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
    total_steps: int = 0
    selection_mode: str = "auto"
    active_model: Optional[str] = None
    prompt_mode: str = "default"
    thinking_level: str = "auto"
    plan_mode: bool = False
    plan_items: List[Dict[str, str]] = field(default_factory=list)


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
            "total_steps": rec.total_steps,
            "selection_mode": rec.selection_mode,
            "active_model": rec.active_model,
            "prompt_mode": rec.prompt_mode,
            "thinking_level": rec.thinking_level,
            "plan_mode": rec.plan_mode,
            "plan_items": rec.plan_items,
        }
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')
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
