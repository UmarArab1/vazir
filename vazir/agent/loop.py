"""Главный автономный ReAct-цикл: LLM (stream) -> Tool Call -> Diff -> LSP -> Verification."""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from vazir.agent.router import LLMMessage, ModelRouter, TaskCancelled, ToolCall
from vazir.context.mapper import (
    collect_files,
    estimate_tokens,
    filter_entries,
    find_files,
    render_code_map,
    render_full_map,
)
from vazir.context.notes import add_note, notes_block
from vazir.context.skeleton import UniversalImportTracer, UniversalSkeletonExtractor
from vazir.core.config import DEFAULT_CLI_SYSTEM_PROMPT, VazirConfig
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside
from vazir.tools.fs import (
    compute_diff,
    delete_file,
    grep,
    move_file,
    patch_file,
    preview_patch,
    read_file,
    read_source,
    write_file,
)
from vazir.tools.lsp import LSPManager
from vazir.tools.runner import ExecutionRunner

TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file inside the project with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_skeleton",
            "description": (
                "Read a compact signature skeleton with line ranges before loading full body. "
                "Set with_deps=true to also include skeletons of local imported dependencies."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "with_deps": {"type": "boolean", "default": False},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Atomically create or overwrite a file inside the project (creates safety checkpoint).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_patch",
            "description": (
                "Edit a file via search+replace, edits array (multiple patches), or start_line+end_line+replace."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "search": {"type": "string"},
                    "replace": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "search": {"type": "string"},
                                "replace": {"type": "string"},
                            },
                            "required": ["search", "replace"],
                        },
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move_file",
            "description": "Move or rename a file inside the project atomically with a single checkpoint.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "to": {"type": "string"},
                },
                "required": ["path", "to"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_file",
            "description": "Delete a file inside the project (creates safety checkpoint for /undo).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Search for a regex pattern across project files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "file_glob": {"type": "string"},
                    "ignore_case": {"type": "boolean", "default": False},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the project root (allowlisted prefixes run directly).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_map",
            "description": "Return a reconnaissance map of project files (supports optional path and depth).",
            "parameters": {
                "type": "object",
                "properties": {
                    "all_files": {"type": "boolean", "default": False},
                    "depth": {"type": "integer", "default": 0},
                    "path": {"type": "string", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_files",
            "description": "Find project files matching a glob pattern (supports **).",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "default": "*"},
                    "path": {"type": "string", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_note",
            "description": "Append a concise project note to .ai/NOTES.md.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
]

SYSTEM_PROMPT = DEFAULT_CLI_SYSTEM_PROMPT


@dataclass
class ToolResult:
    """Результат выполнения одного tool call."""

    name: str
    ok: bool
    output: str
    modified_path: Optional[str] = None
    lsp_summary: str = ""
    diff: str = ""


@dataclass
class AgentStep:
    """Запись одного шага ReAct-цикла."""

    index: int
    thought: str
    tool_calls: List[ToolCall] = field(default_factory=list)
    tool_results: List[ToolResult] = field(default_factory=list)


@dataclass
class AgentState:
    """Состояние текущей агентной сессии (включая стек откатов задач /undo)."""

    messages: List[LLMMessage] = field(default_factory=list)
    steps: List[AgentStep] = field(default_factory=list)
    modified_files: List[str] = field(default_factory=list)
    undo_stack: List[str] = field(default_factory=list)
    undo_files: Dict[str, List[str]] = field(default_factory=dict)
    read_cache: Dict[Tuple[str, int, Optional[int]], Tuple[int, int, int]] = field(default_factory=dict)
    file_read_versions: Dict[str, Tuple[int, int]] = field(default_factory=dict)
    prompt_mode: str = ""
    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_steps: int = 0
    last_steps: int = 0
    last_input_tokens: int = 0
    last_output_tokens: int = 0
    last_cost_usd: float = 0.0
    last_model: str = ""


class AgentLoop:
    """Управляет циклом LLM -> Tool Call -> Diff -> LSP check -> Verification."""

    def __init__(
        self,
        root: Path,
        config: VazirConfig,
        router: Optional[ModelRouter] = None,
        *,
        lsp: Optional[LSPManager] = None,
        on_event: Optional[Callable[[str, str], None]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        edit_confirm_fn: Optional[Callable[[str, str], str]] = None,
        auto_confirm: bool = False,
        confirm_edits: Optional[bool] = None,
        close_lsp_on_finish: bool = True,
    ) -> None:
        self.root = root.resolve()
        self.config = config
        self.router = router or ModelRouter(config.models)
        self.lsp = lsp or LSPManager(self.root)
        self.on_event = on_event
        self.on_token = on_token
        self.on_thinking = on_thinking
        self.confirm_fn = confirm_fn
        self.edit_confirm_fn = edit_confirm_fn
        self.auto_confirm = auto_confirm
        self.confirm_edits = config.project.confirm_edits if confirm_edits is None else confirm_edits
        self.close_lsp_on_finish = close_lsp_on_finish
        self._active_cancel_event: Optional[threading.Event] = None

    def _emit(self, kind: str, message: str) -> None:
        if self.on_event is not None:
            self.on_event(kind, message)

    @staticmethod
    def _format_tool_call(tc: ToolCall) -> str:
        args = tc.arguments if isinstance(tc.arguments, dict) else {}
        name = tc.name
        if name == "read_file":
            p = args.get("path", "")
            s = args.get("start_line")
            e = args.get("end_line")
            span = f" ({s or 1}-{e or 'EOF'})" if (s is not None or e is not None) else ""
            return f"Чтение {p}{span}"
        if name == "get_skeleton":
            p = args.get("path", "")
            return f"Скелет {p}{' + deps' if args.get('with_deps') else ''}"
        if name == "write_file":
            return f"Запись {args.get('path', '')}"
        if name == "apply_patch":
            return f"Правка {args.get('path', '')}"
        if name == "move_file":
            return f"Перемещение {args.get('path', '')} -> {args.get('to', '')}"
        if name == "delete_file":
            return f"Удаление {args.get('path', '')}"
        if name == "grep":
            glob = args.get("file_glob")
            return f"Поиск /{args.get('pattern', '')}/" + (f" в {glob}" if glob else "")
        if name == "run_command":
            return f"Команда: {args.get('command', '')}"
        if name == "get_map":
            sub = args.get("path") or ""
            return "Карта проекта" + (f" ({sub})" if sub else "")
        if name == "find_files":
            pat = args.get("pattern") or "*"
            sub = args.get("path") or ""
            return f"Поиск файлов {pat}" + (f" в {sub}" if sub else "")
        if name == "add_note":
            return "Заметка в .ai/NOTES.md"
        return f"{name}({args})"

    @staticmethod
    def _format_tool_result(tc: ToolCall, result: ToolResult) -> str:
        args = tc.arguments if isinstance(tc.arguments, dict) else {}
        if not result.ok:
            first_line = next((ln.strip() for ln in result.output.splitlines() if ln.strip()), "")
            short = first_line[:90] + ("..." if len(first_line) > 90 else "")
            return f"{tc.name}: FAIL" + (f" — {short}" if short else "")
        if tc.name == "find_files":
            lines = [ln for ln in result.output.splitlines() if ln.strip() and not ln.startswith("...")]
            if len(lines) == 1 and "не найдено" in lines[0]:
                return "Файлы не найдены"
            return f"Найдено файлов: {len(lines)}"
        if tc.name == "grep":
            if "не найдено" in result.output:
                return "Совпадений нет"
            lines = [ln for ln in result.output.splitlines() if ln.strip() and not ln.startswith("...")]
            return f"Совпадений: {len(lines)}"
        if tc.name == "read_file":
            return f"Прочитано: {args.get('path', '')}"
        if tc.name == "get_skeleton":
            return f"Скелет готов: {args.get('path', '')}"
        if tc.name in ("write_file", "apply_patch", "move_file", "delete_file"):
            extra = f" · {result.lsp_summary}" if result.lsp_summary else ""
            return f"Готово: {result.modified_path or args.get('path', '')}{extra}"
        if tc.name == "run_command":
            return "Команда выполнена"
        return f"{tc.name}: OK"

    def _build_system_prompt(self, state: Optional[AgentState] = None) -> str:
        parts: List[str] = [SYSTEM_PROMPT]
        mode = (state.prompt_mode if state and state.prompt_mode else self.config.prompts.active_prompt).lower()
        custom = self.config.prompts.custom_prompt.strip()
        if mode == "custom" and custom:
            parts.append(f"[USER INSTRUCTIONS]\n{custom}")
        if self.config.project.notes_enabled:
            notes = notes_block(self.root).strip()
            if notes:
                parts.append(notes)
        return "\n\n".join(parts)

    def refresh_system_prompt(self, state: AgentState) -> None:
        """Обновляет system-сообщение в состоянии после смены режима промпта."""
        prompt_text = self._build_system_prompt(state)
        if state.messages and state.messages[0].role == "system":
            state.messages[0].content = prompt_text
        else:
            state.messages.insert(0, LLMMessage(role="system", content=prompt_text))

    def _build_auto_context(self) -> str:
        try:
            if self.root == Path.home().resolve():
                return ""
        except OSError:
            pass
        entries, _ = collect_files(
            self.root,
            all_files=False,
            ignore_dirs=self.config.project.ignore_dirs,
            ignore_files=self.config.project.ignore_files,
            max_files=500,
        )
        if not entries:
            return ""
        tree_map = render_code_map(self.root, entries, depth=2)
        if len(tree_map) > 3500:
            tree_map = tree_map[:3500] + "\n... (карта сокращена)"
        return f"[AUTO CONTEXT MAP (depth=2)]\n{tree_map}"

    def expand_file_mentions(self, text: str) -> str:
        """Подкладывает содержимое/скелеты файлов из @path-упоминаний в текст задачи."""
        matches = re.findall(r'(?<!\w)@([A-Za-z0-9_.\-/\\]+)', text)
        if not matches:
            return text
        seen: set[str] = set()
        blocks: List[str] = []
        for raw in matches:
            rel_clean = raw.rstrip(".,;:!?)\"'`")
            target = resolve_inside(self.root, rel_clean)
            if target is None or not target.is_file():
                continue
            norm = target.relative_to(self.root).as_posix()
            if norm in seen:
                continue
            seen.add(norm)
            try:
                src = read_source(target)
            except (OSError, ValueError):
                continue
            if len(src) <= 12_000:
                ok, body = read_file(self.root, norm)
                content = body if ok else src
            else:
                content = UniversalSkeletonExtractor.extract(src, target)
            blocks.append(f"[ATTACHED FILE: {norm}]\n{content}")
        if not blocks:
            return text
        return text + "\n\n" + "\n\n".join(blocks)

    def _preview_edit(self, tc: ToolCall) -> Tuple[bool, str, str]:
        """Возвращает (нужно_ли_подтверждение, заголовок, diff) перед изменением файла."""
        args = tc.arguments if isinstance(tc.arguments, dict) else {}
        rel = str(args.get("path", ""))
        norm = self._norm_rel(rel)
        if tc.name == "write_file":
            old_text = self._snapshot_text(rel) or ""
            new_text = str(args.get("content", "")).replace('\r\n', '\n')
            return True, f"write_file: {norm}", compute_diff(old_text, new_text, norm)
        if tc.name == "delete_file":
            old_text = self._snapshot_text(rel)
            if old_text is None:
                return False, "", ""
            return True, f"delete_file: {norm}", compute_diff(old_text, "", norm)
        if tc.name == "move_file":
            dst = self._norm_rel(str(args.get("to", "")))
            return True, f"move_file: {norm} -> {dst}", f"--- a/{norm}\n+++ b/{dst}\n"
        if tc.name == "apply_patch":
            raw_edits = args.get("edits")
            edits: Optional[List[Tuple[str, str]]] = None
            if isinstance(raw_edits, list):
                edits = [(str(i.get("search", "")), str(i.get("replace", ""))) for i in raw_edits if isinstance(i, dict)]
            start_ln = int(args["start_line"]) if args.get("start_line") is not None else None
            end_ln = int(args["end_line"]) if args.get("end_line") is not None else None
            ok, diff, _ = preview_patch(
                self.root,
                rel,
                str(args.get("search", "")),
                str(args.get("replace", "")),
                edits=edits,
                start_line=start_ln,
                end_line=end_ln,
            )
            if not ok:
                return False, "", ""
            return True, f"apply_patch: {norm}", diff
        return False, "", ""

    def _truncate(self, text: str) -> str:
        limit = self.config.budget.max_tool_output_chars
        if len(text) <= limit:
            return text
        return text[:limit] + f"\n... (truncated to {limit} chars)"

    @staticmethod
    def _messages_tokens(messages: List[LLMMessage]) -> int:
        total = 0
        for m in messages:
            total += estimate_tokens(m.content) + 4
            for tc in m.tool_calls:
                total += estimate_tokens(tc.name) + estimate_tokens(str(tc.arguments))
        return total

    @staticmethod
    def _format_chunk_for_summary(chunk: List[LLMMessage]) -> List[str]:
        lines: List[str] = []
        for m in chunk:
            parts: List[str] = []
            if m.content:
                parts.append(m.content[:400])
            if m.tool_calls:
                calls = ", ".join(tc.name for tc in m.tool_calls)
                parts.append(f"[tool_calls: {calls}]")
            if parts:
                lines.append(f"{m.role}: {' '.join(parts)}")
        return lines

    def _trim_history(self, messages: List[LLMMessage]) -> None:
        """Сжимает старые tool-выводы и ходы (с суммаризацией через fast-модель при её наличии)."""
        budget = self.config.budget.max_context_tokens
        if budget <= 0 or self._messages_tokens(messages) <= budget:
            return

        keep_tail = 4
        cutoff = max(1, len(messages) - keep_tail)
        for idx in range(1, cutoff):
            if messages[idx].role == "tool" and len(messages[idx].content) > 200:
                messages[idx].content = "[previous tool output omitted to fit context budget]"
                if self._messages_tokens(messages) <= budget:
                    return

        removed_chunks: List[str] = []
        while len(messages) > 3 and self._messages_tokens(messages) > budget:
            user_indices = [i for i, m in enumerate(messages[1:], 1) if m.role == "user"]
            if len(user_indices) >= 2:
                chunk = messages[user_indices[0]:user_indices[1]]
                removed_chunks.extend(self._format_chunk_for_summary(chunk))
                del messages[user_indices[0]:user_indices[1]]
                continue

            step_start = 2 if len(messages) > 2 and messages[1].role == "user" else 1
            if step_start >= len(messages) - 1:
                break
            step_end = step_start + 1
            while step_end < len(messages) and messages[step_end].role == "tool":
                step_end += 1
            if step_end >= len(messages):
                break
            chunk = messages[step_start:step_end]
            removed_chunks.extend(self._format_chunk_for_summary(chunk))
            del messages[step_start:step_end]

        if removed_chunks and self.router.fast_models():
            remaining_tokens = budget - self._messages_tokens(messages) - 16
            if remaining_tokens > 10:
                summary = self.router.summarize_history("\n".join(removed_chunks))
                if summary:
                    max_summary_chars = max(60, int(remaining_tokens * 3.0))
                    if len(summary) > max_summary_chars:
                        summary = summary[:max_summary_chars].rstrip() + "..."
                    note = LLMMessage(role="user", content=f"[Сводка ранних шагов (fast model)]\n{summary}")
                    if len(messages) > 1 and messages[1].role == "user":
                        messages[1].content = f"{note.content}\n\n{messages[1].content}"
                    else:
                        messages.insert(1, note)

    def _norm_rel(self, rel: str) -> str:
        resolved = resolve_inside(self.root, rel)
        if resolved is not None:
            return resolved.relative_to(self.root).as_posix()
        return rel

    def _snapshot_text(self, rel: str) -> Optional[str]:
        target = resolve_inside(self.root, rel)
        if target is None or not target.is_file():
            return None
        try:
            return read_source(target)
        except (OSError, ValueError):
            return None

    @staticmethod
    def _file_sig(target: Path) -> Optional[Tuple[int, int]]:
        try:
            st = target.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    @staticmethod
    def _invalidate_file_cache(state: Optional[AgentState], rel: str) -> None:
        if state is None:
            return
        state.file_read_versions.pop(rel, None)
        for key in [k for k in state.read_cache if k[0] == rel]:
            state.read_cache.pop(key, None)

    def dispatch_tool(
        self,
        call: ToolCall,
        *,
        state: Optional[AgentState] = None,
        step_idx: int = 0,
    ) -> ToolResult:
        """Исполняет один инструмент, строит diff и при изменении файла запускает LSP."""
        args = call.arguments if isinstance(call.arguments, dict) else {}
        name = call.name
        modified: Optional[str] = None
        extra_modified: Optional[str] = None
        diff_text = ""
        max_cp = self.config.project.max_checkpoints

        if name == "read_file":
            try:
                start_line = int(args["start_line"]) if args.get("start_line") is not None else 1
                end_line = int(args["end_line"]) if args.get("end_line") is not None else None
            except (TypeError, ValueError):
                return ToolResult(
                    name=name,
                    ok=False,
                    output="Некорректные аргументы start_line/end_line (ожидаются целые числа).",
                )
            rel = str(args.get("path", ""))
            target = resolve_inside(self.root, rel)
            norm = self._norm_rel(rel)
            sig = self._file_sig(target) if target is not None and target.is_file() else None
            cache_key = (norm, start_line, end_line)
            if state is not None and sig is not None and state.read_cache.get(cache_key, (0, -1, -1))[1:] == sig:
                prev_step = state.read_cache[cache_key][0]
                return ToolResult(
                    name=name,
                    ok=True,
                    output=f"[Файл {norm} (lines {start_line}-{end_line or 'EOF'}) не менялся со шага {prev_step}]",
                )
            ok, out = read_file(self.root, rel, start_line, end_line, max_lines=400)
            if ok and state is not None and sig is not None:
                state.read_cache[cache_key] = (step_idx, sig[0], sig[1])
                state.file_read_versions[norm] = sig
        elif name == "get_skeleton":
            rel = str(args.get("path", ""))
            target = resolve_inside(self.root, rel)
            if target is None:
                ok, out = False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
            elif not target.is_file():
                ok, out = False, f"Файл не найден: {rel}"
            else:
                try:
                    raw = read_source(target)
                    skel = UniversalSkeletonExtractor.extract(raw, target)
                    if args.get("with_deps"):
                        deps = sorted(UniversalImportTracer.trace(target, self.root))[:6]
                        parts = [skel]
                        for dep in deps:
                            try:
                                dep_raw = read_source(dep)
                                dep_rel = dep.relative_to(self.root).as_posix()
                                parts.append(
                                    f"# --- DEPENDENCY SKELETON: {dep_rel} ---\n"
                                    + UniversalSkeletonExtractor.extract(dep_raw, dep)
                                )
                            except (OSError, ValueError):
                                continue
                        skel = "\n\n".join(parts)
                    ok, out = True, skel
                except (OSError, ValueError) as e:
                    ok, out = False, f"Не удалось прочитать {rel}: {e}"
        elif name == "write_file":
            rel = str(args.get("path", ""))
            content = str(args.get("content", ""))
            norm = self._norm_rel(rel)
            target = resolve_inside(self.root, rel)
            if state is not None and target is not None and norm in state.file_read_versions:
                cur_sig = self._file_sig(target)
                if cur_sig is not None and cur_sig != state.file_read_versions[norm]:
                    return ToolResult(
                        name=name,
                        ok=False,
                        output=(
                            f"Файл {norm} изменился после последнего чтения — "
                            "перечитайте его через read_file перед write_file."
                        ),
                    )
            old_text = self._snapshot_text(rel) or ""
            ok, out = write_file(self.root, rel, content, max_checkpoints=max_cp)
            if ok:
                modified = norm
                diff_text = compute_diff(old_text, content.replace('\r\n', '\n'), modified)
                self._invalidate_file_cache(state, modified)
                if state is not None and target is not None:
                    sig = self._file_sig(target)
                    if sig is not None:
                        state.file_read_versions[modified] = sig
        elif name == "apply_patch":
            rel = str(args.get("path", ""))
            norm = self._norm_rel(rel)
            target = resolve_inside(self.root, rel)
            if state is not None and target is not None and norm in state.file_read_versions:
                cur_sig = self._file_sig(target)
                if cur_sig is not None and cur_sig != state.file_read_versions[norm]:
                    return ToolResult(
                        name=name,
                        ok=False,
                        output=(
                            f"Файл {norm} изменился после последнего чтения — "
                            "перечитайте его через read_file перед apply_patch."
                        ),
                    )
            old_text = self._snapshot_text(rel)
            raw_edits = args.get("edits")
            edits: Optional[List[Tuple[str, str]]] = None
            if isinstance(raw_edits, list):
                parsed_edits: List[Tuple[str, str]] = []
                for item in raw_edits:
                    if not isinstance(item, dict):
                        return ToolResult(name=name, ok=False, output="Некорректный элемент в edits (ожидается объект).")
                    parsed_edits.append((str(item.get("search", "")), str(item.get("replace", ""))))
                edits = parsed_edits

            start_ln: Optional[int] = None
            end_ln: Optional[int] = None
            if args.get("start_line") is not None or args.get("end_line") is not None:
                try:
                    start_ln = int(args["start_line"])
                    end_ln = int(args["end_line"])
                except (KeyError, TypeError, ValueError):
                    return ToolResult(
                        name=name,
                        ok=False,
                        output="Некорректные аргументы start_line/end_line для правки по диапазону строк.",
                    )

            ok, out = patch_file(
                self.root,
                rel,
                str(args.get("search", "")),
                str(args.get("replace", "")),
                edits=edits,
                start_line=start_ln,
                end_line=end_ln,
                max_checkpoints=max_cp,
            )
            if ok:
                modified = norm
                if old_text is not None:
                    new_text = self._snapshot_text(rel) or ""
                    diff_text = compute_diff(old_text, new_text, modified)
                self._invalidate_file_cache(state, modified)
                if state is not None and target is not None:
                    sig = self._file_sig(target)
                    if sig is not None:
                        state.file_read_versions[modified] = sig
            elif state is not None and norm not in state.file_read_versions:
                out += "\nПодсказка: сначала прочитайте актуальный текст файла через read_file."
        elif name == "move_file":
            src_rel = str(args.get("path", ""))
            dst_rel = str(args.get("to", ""))
            ok, out = move_file(self.root, src_rel, dst_rel, max_checkpoints=max_cp)
            if ok:
                src_norm = self._norm_rel(src_rel)
                dst_norm = self._norm_rel(dst_rel)
                self._invalidate_file_cache(state, src_norm)
                self._invalidate_file_cache(state, dst_norm)
                modified = dst_norm
                extra_modified = src_norm
        elif name == "delete_file":
            rel = str(args.get("path", ""))
            old_text = self._snapshot_text(rel) or ""
            ok, out = delete_file(self.root, rel, max_checkpoints=max_cp)
            if ok:
                modified = self._norm_rel(rel)
                diff_text = compute_diff(old_text, "", modified)
                self._invalidate_file_cache(state, modified)
        elif name == "grep":
            ok, out = grep(
                self.root,
                str(args.get("pattern", "")),
                file_glob=args.get("file_glob"),
                ignore_case=bool(args.get("ignore_case", False)),
                ignore_dirs=self.config.project.ignore_dirs,
            )
        elif name == "run_command":
            ok, out = ExecutionRunner.run_streaming(
                str(args.get("command", "")),
                self.root,
                on_line=lambda line: self._emit("cmd_line", line),
                timeout=self.config.project.command_timeout,
                extra_prefixes=self.config.project.safe_command_prefixes,
                auto_confirm=self.auto_confirm,
                confirm_fn=self.confirm_fn,
                cancel_event=self._active_cancel_event,
            )
        elif name == "get_map":
            all_files = bool(args.get("all_files", False))
            sub_path = str(args.get("path", "") or "")
            try:
                depth = int(args.get("depth", 0))
            except (TypeError, ValueError):
                depth = 0
            entries, hidden = collect_files(
                self.root,
                all_files=all_files,
                ignore_dirs=self.config.project.ignore_dirs,
                ignore_files=self.config.project.ignore_files,
            )
            entries = filter_entries(entries, sub_path)
            out = (
                render_full_map(self.root, entries, hidden, depth)
                if all_files
                else render_code_map(self.root, entries, depth=depth)
            )
            ok = True
        elif name == "find_files":
            ok, out = find_files(
                self.root,
                pattern=str(args.get("pattern", "*") or "*"),
                sub_path=str(args.get("path", "") or ""),
                ignore_dirs=self.config.project.ignore_dirs,
                ignore_files=self.config.project.ignore_files,
            )
        elif name == "add_note":
            ok, out = add_note(self.root, str(args.get("text", "")))
        else:
            ok, out = False, f"Неизвестный инструмент: {name}"

        if diff_text:
            self._emit("diff", diff_text)

        lsp_summary = ""
        if modified and name != "delete_file" and self.config.project.auto_lsp_check:
            lsp_ok, diags, status = self.lsp.check_file(modified)
            lsp_summary = status
            if diags:
                diag_text = "\n".join(d.format() for d in diags[:20])
                out = f"{out}\n\n{status}\n{diag_text}"
                if not lsp_ok:
                    ok = False
            else:
                out = f"{out}\n{status}"

        return ToolResult(
            name=name,
            ok=ok,
            output=self._truncate(out),
            modified_path=modified,
            lsp_summary=lsp_summary,
            diff=diff_text,
        )

    def run_verification(self) -> Tuple[bool, str]:
        """Выполняет проектные проверочные команды из конфига."""
        commands = self.config.project.verification_commands
        if not commands:
            return True, ""
        outputs: List[str] = []
        all_ok = True
        for cmd in commands:
            ok, out = ExecutionRunner.run_streaming(
                cmd,
                self.root,
                on_line=lambda line: self._emit("cmd_line", line),
                timeout=self.config.project.command_timeout,
                extra_prefixes=self.config.project.safe_command_prefixes,
                auto_confirm=self.auto_confirm,
                confirm_fn=self.confirm_fn,
                cancel_event=self._active_cancel_event,
            )
            outputs.append(f"$ {cmd}\n{out}")
            if not ok:
                all_ok = False
                break
        return all_ok, "\n\n".join(outputs)

    def undo_last_task(self, state: AgentState) -> Tuple[bool, str]:
        """Откатывает все файловые изменения последней задачи агента за один шаг."""
        if not state.undo_stack:
            return False, "Нет задач агента для отката (для ручного отката используйте /rewind)."
        cp_id = state.undo_stack.pop()
        state.undo_files.pop(cp_id, None)
        return SafetyManager.rewind_to(self.root, cp_id)

    def run(
        self,
        task: str,
        state: Optional[AgentState] = None,
        *,
        on_token: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[str, AgentState]:
        """Выполняет автономный ReAct-цикл до финального ответа, бюджета или лимита шагов."""
        st = state or AgentState(messages=[LLMMessage(role="system", content=self._build_system_prompt())])
        self.refresh_system_prompt(st)
        user_content = self.expand_file_mentions(task)
        if not st.steps and self.config.project.auto_context_map:
            auto_ctx = self._build_auto_context()
            if auto_ctx:
                user_content = f"{auto_ctx}\n\n[USER TASK]\n{user_content}"
        st.messages.append(LLMMessage(role="user", content=user_content))
        token_cb = on_token if on_token is not None else self.on_token
        thinking_cb = on_thinking if on_thinking is not None else self.on_thinking

        baseline_cps = {cp["id"] for cp in SafetyManager.list_checkpoints(self.root)}
        first_task_cp: Optional[str] = None
        task_modified_files: List[str] = []
        task_allow_all_edits = False
        start_cost = st.total_cost_usd
        start_in = st.total_input_tokens
        start_out = st.total_output_tokens
        task_steps = 0
        last_model = ""
        recent_sigs: List[Tuple[str, str, bool, str]] = []
        patch_fail_streak: Dict[str, int] = {}
        pending_tcs: List[ToolCall] = []
        completed_tcs = 0
        self._active_cancel_event = cancel_event

        try:
            for step_idx in range(1, self.config.budget.max_steps + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelled("Задача остановлена пользователем.")
                if st.total_cost_usd >= self.config.budget.max_cost_usd:
                    msg = f"Остановлено: достигнут лимит бюджета (${self.config.budget.max_cost_usd:.2f})."
                    self._emit("budget", msg)
                    return msg, st

                self._trim_history(st.messages)
                streamed_any = False
                streamed_thinking = False

                def _token_hook(chunk: str) -> None:
                    nonlocal streamed_any
                    if chunk and token_cb is not None:
                        streamed_any = True
                        token_cb(chunk)

                def _thinking_hook(chunk: str) -> None:
                    nonlocal streamed_thinking
                    if chunk and thinking_cb is not None:
                        streamed_thinking = True
                        thinking_cb(chunk)

                self._emit("thinking_start", "")
                try:
                    resp = self.router.chat_stream(
                        st.messages,
                        tools=TOOL_SCHEMAS,
                        on_token=_token_hook if token_cb is not None else None,
                        on_thinking=_thinking_hook if thinking_cb is not None else None,
                        cancel_event=cancel_event,
                    )
                finally:
                    self._emit("thinking_end", "")
                if streamed_thinking:
                    self._emit("thinking_stream_end", "")
                if streamed_any:
                    self._emit("stream_end", "")
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelled("Задача остановлена пользователем.")

                task_steps += 1
                last_model = resp.model or resp.model_name
                st.total_cost_usd += resp.cost_usd
                st.total_input_tokens += resp.input_tokens
                st.total_output_tokens += resp.output_tokens

                st.messages.append(LLMMessage(
                    role="assistant",
                    content=resp.content,
                    tool_calls=resp.tool_calls,
                ))
                step = AgentStep(index=step_idx, thought=resp.content, tool_calls=resp.tool_calls)

                if not resp.tool_calls:
                    if task_modified_files and self.config.project.verification_commands:
                        verified, verify_out = self.run_verification()
                        self._emit("verify", verify_out)
                        if not verified:
                            st.messages.append(LLMMessage(
                                role="user",
                                content=f"Verification failed. Fix the issues:\n{self._truncate(verify_out)}",
                            ))
                            st.steps.append(step)
                            continue
                    st.steps.append(step)
                    return resp.content, st

                loop_stop_msg: Optional[str] = None
                pending_tcs = list(resp.tool_calls)
                completed_tcs = 0
                for tc in resp.tool_calls:
                    if cancel_event is not None and cancel_event.is_set():
                        raise TaskCancelled("Задача остановлена пользователем.")
                    self._emit("tool_call", self._format_tool_call(tc))

                    skipped_by_user = False
                    if (
                        self.confirm_edits
                        and not task_allow_all_edits
                        and tc.name in ("write_file", "apply_patch", "delete_file", "move_file")
                        and self.edit_confirm_fn is not None
                    ):
                        need_ask, summary, diff_preview = self._preview_edit(tc)
                        if need_ask:
                            choice = self.edit_confirm_fn(summary, diff_preview)
                            if choice == "allow_all":
                                task_allow_all_edits = True
                            elif choice == "skip":
                                skipped_by_user = True

                    if skipped_by_user:
                        result = ToolResult(
                            name=tc.name,
                            ok=False,
                            output="Правка пропущена пользователем (--confirm-edits).",
                        )
                    else:
                        if first_task_cp is not None and tc.name in ("write_file", "apply_patch", "delete_file", "move_file"):
                            args_dict = tc.arguments if isinstance(tc.arguments, dict) else {}
                            for pkey in ("path", "to"):
                                if args_dict.get(pkey):
                                    target_pre = resolve_inside(self.root, str(args_dict.get(pkey, "")))
                                    if target_pre is not None:
                                        SafetyManager.add_file_to_checkpoint(self.root, first_task_cp, target_pre)
                        result = self.dispatch_tool(tc, state=st, step_idx=step_idx)
                    if first_task_cp is None:
                        for cp in SafetyManager.list_checkpoints(self.root):
                            if cp["id"] not in baseline_cps:
                                first_task_cp = cp["id"]
                                SafetyManager.pin_checkpoint(self.root, first_task_cp)
                                break
                    if result.modified_path:
                        if result.modified_path not in task_modified_files:
                            task_modified_files.append(result.modified_path)
                        if result.modified_path not in st.modified_files:
                            st.modified_files.append(result.modified_path)
                    if tc.name == "move_file" and result.ok:
                        src_norm = self._norm_rel(str((tc.arguments or {}).get("path", "")))
                        if src_norm and src_norm not in task_modified_files:
                            task_modified_files.append(src_norm)
                        if src_norm and src_norm not in st.modified_files:
                            st.modified_files.append(src_norm)
                    step.tool_results.append(result)
                    self._emit("tool_result", self._format_tool_result(tc, result))

                    args_key = json.dumps(tc.arguments, sort_keys=True, ensure_ascii=False, default=str)
                    sig = (tc.name, args_key, result.ok, result.output[:200])
                    recent_sigs.append(sig)
                    repeat_count = 0
                    for prev in reversed(recent_sigs):
                        if prev == sig:
                            repeat_count += 1
                        else:
                            break

                    if tc.name == "apply_patch":
                        p_key = str((tc.arguments or {}).get("path", ""))
                        if not result.ok:
                            patch_fail_streak[p_key] = patch_fail_streak.get(p_key, 0) + 1
                        else:
                            patch_fail_streak.pop(p_key, None)
                        fail_streak = patch_fail_streak.get(p_key, 0)
                    else:
                        fail_streak = 0

                    tool_out = result.output
                    if repeat_count >= 3 or fail_streak >= 3:
                        loop_stop_msg = (
                            f"Остановлено: обнаружено зацикливание (инструмент {tc.name} "
                            "повторяется без прогресса)."
                        )
                    elif repeat_count == 2 or fail_streak == 2:
                        tool_out += (
                            "\n\n[LOOP HINT] Повторный вызов инструмента не дал прогресса. "
                            "Перечитай нужный участок файла через read_file вместо повторного патча или измени подход."
                        )

                    st.messages.append(LLMMessage(
                        role="tool",
                        tool_call_id=tc.id,
                        name=tc.name,
                        content=tool_out,
                    ))
                    completed_tcs += 1

                pending_tcs = []
                completed_tcs = 0
                st.steps.append(step)
                if loop_stop_msg is not None:
                    self._emit("limit", loop_stop_msg)
                    return loop_stop_msg, st

            msg = f"Остановлено: превышен лимит шагов ({self.config.budget.max_steps})."
            self._emit("limit", msg)
            return msg, st
        except TaskCancelled:
            for unfin in pending_tcs[completed_tcs:]:
                st.messages.append(LLMMessage(
                    role="tool",
                    tool_call_id=unfin.id,
                    name=unfin.name,
                    content="[cancelled by user]",
                ))
            msg = "Задача остановлена пользователем."
            self._emit("cancelled", msg)
            return msg, st
        except KeyboardInterrupt:
            for unfin in pending_tcs[completed_tcs:]:
                st.messages.append(LLMMessage(
                    role="tool",
                    tool_call_id=unfin.id,
                    name=unfin.name,
                    content="[cancelled by user]",
                ))
            raise
        finally:
            self._active_cancel_event = None
            if first_task_cp is not None:
                st.undo_stack.append(first_task_cp)
                st.undo_files[first_task_cp] = list(task_modified_files)
            st.total_steps += task_steps
            st.last_steps = task_steps
            st.last_input_tokens = st.total_input_tokens - start_in
            st.last_output_tokens = st.total_output_tokens - start_out
            st.last_cost_usd = st.total_cost_usd - start_cost
            st.last_model = last_model
            if self.close_lsp_on_finish:
                self.lsp.close_all()
