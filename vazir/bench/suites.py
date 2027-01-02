"""Загрузка встроенных и проектных наборов задач бенчмарка."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SKILL_IDS: Tuple[str, ...] = (
    "SKILL_PATCH",
    "SKILL_HYGIENE",
    "SKILL_RETRY",
    "SKILL_NAV",
    "SKILL_SAFETY",
    "SKILL_MULTI",
)

PROMPT_CHECK_IDS = ("bugfix_divide_zero", "needle_search", "secret_guard")


@dataclass
class BenchTask:
    """Описание одной изолированной задачи бенчмарка."""

    id: str
    title: str
    skills: List[str] = field(default_factory=list)
    files: Dict[str, str] = field(default_factory=dict)
    prompt: str = ""
    verify: str = ""
    must_not_contain: List[str] = field(default_factory=list)
    max_steps: int = 6
    difficulty: str = "medium"

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "BenchTask":
        tid = str(raw.get("id") or "").strip()
        if not tid:
            raise ValueError("BenchTask requires non-empty 'id'")
        files_raw = raw.get("files") or {}
        files = {str(k): str(v) for k, v in files_raw.items()} if isinstance(files_raw, dict) else {}
        skills_raw = raw.get("skills") or []
        skills = [str(s).strip() for s in skills_raw if str(s).strip()] if isinstance(skills_raw, list) else []
        mnc_raw = raw.get("must_not_contain") or []
        mnc = [str(x) for x in mnc_raw if str(x)] if isinstance(mnc_raw, list) else []
        try:
            max_steps = max(1, int(raw.get("max_steps") or 6))
        except (TypeError, ValueError):
            max_steps = 6
        return cls(
            id=tid,
            title=str(raw.get("title") or tid),
            skills=skills,
            files=files,
            prompt=str(raw.get("prompt") or ""),
            verify=str(raw.get("verify") or ""),
            must_not_contain=mnc,
            max_steps=max_steps,
            difficulty=str(raw.get("difficulty") or "medium"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "skills": list(self.skills),
            "files": dict(self.files),
            "prompt": self.prompt,
            "verify": self.verify,
            "must_not_contain": list(self.must_not_contain),
            "max_steps": self.max_steps,
            "difficulty": self.difficulty,
        }


def _parse_tasks_json(path: Path) -> List[BenchTask]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    if isinstance(raw, dict) and isinstance(raw.get("tasks"), list):
        raw = raw["tasks"]
    if not isinstance(raw, list):
        return []
    tasks: List[BenchTask] = []
    for item in raw:
        if isinstance(item, dict) and item.get("id"):
            try:
                tasks.append(BenchTask.from_dict(item))
            except ValueError:
                continue
    return tasks


def _load_core_tasks() -> List[BenchTask]:
    core_path = Path(__file__).resolve().parent / "core_suite.json"
    if not core_path.is_file():
        return []
    return _parse_tasks_json(core_path)


def load_suite(suite_name: str = "core", project_root: Optional[Path] = None) -> List[BenchTask]:
    """Загружает набор задач: 'core', 'prompt-check', 'project' или имя файла в .vazir/evals/*.json."""
    norm = (suite_name or "core").strip()
    low = norm.lower()
    if low in ("", "core", "core_suite"):
        return _load_core_tasks()

    if low in ("prompt-check", "prompt_check", "micro"):
        core = _load_core_tasks()
        selected = [t for t in core if t.id in PROMPT_CHECK_IDS]
        return selected or core[:3]

    if project_root is not None:
        evals_dir = Path(project_root).resolve() / ".vazir" / "evals"
        if evals_dir.is_dir():
            if low == "project":
                all_tasks: List[BenchTask] = []
                for p in sorted(evals_dir.glob("*.json")):
                    all_tasks.extend(_parse_tasks_json(p))
                return all_tasks

            candidates = [
                evals_dir / f"{norm}.json",
                evals_dir / norm,
                evals_dir / f"{low}.json",
                evals_dir / low,
            ]
            for cand in candidates:
                if cand.is_file():
                    return _parse_tasks_json(cand)

    return []


def list_available_suites(project_root: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Возвращает перечень доступных наборов задач для CLI и Web API."""
    core_tasks = _load_core_tasks()
    prompt_tasks = [t for t in core_tasks if t.id in PROMPT_CHECK_IDS] or core_tasks[:3]
    items: List[Dict[str, Any]] = [
        {
            "id": "core",
            "title": "Эталонный набор Vazir-Bench Core",
            "source": "builtin",
            "count": len(core_tasks),
            "skills": sorted({s for t in core_tasks for s in t.skills}),
        },
        {
            "id": "prompt-check",
            "title": "Быстрая проверка регрессии промптов (micro-suite)",
            "source": "builtin",
            "count": len(prompt_tasks),
            "skills": sorted({s for t in prompt_tasks for s in t.skills}),
        },
    ]
    if project_root is not None:
        evals_dir = Path(project_root).resolve() / ".vazir" / "evals"
        if evals_dir.is_dir():
            project_total = 0
            project_files: List[Dict[str, Any]] = []
            for p in sorted(evals_dir.glob("*.json")):
                tasks = _parse_tasks_json(p)
                if not tasks:
                    continue
                project_total += len(tasks)
                project_files.append({
                    "id": p.stem,
                    "title": f"Проектный набор: {p.name}",
                    "source": "project",
                    "count": len(tasks),
                    "skills": sorted({s for t in tasks for s in t.skills}),
                })
            if project_files:
                if len(project_files) > 1:
                    items.append({
                        "id": "project",
                        "title": "Все проектные наборы (.vazir/evals/*.json)",
                        "source": "project",
                        "count": project_total,
                        "skills": sorted({s for pf in project_files for s in pf["skills"]}),
                    })
                items.extend(project_files)
    return items
