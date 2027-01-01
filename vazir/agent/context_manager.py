"""Управление контекстом, промптом, @-упоминаниями и сжатием истории AgentLoop."""

from __future__ import annotations

import re
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from vazir.agent import history as _history
from vazir.agent.router import LLMMessage, ModelRouter
from vazir.context.extensions import ExtensionRegistry, extension_context_block, skills_index_block
from vazir.context.mapper import collect_files, render_code_map
from vazir.context.notes import notes_block, repo_rules_block
from vazir.context.skeleton import UniversalSkeletonExtractor
from vazir.core.config import (
    DEFAULT_CLI_SYSTEM_PROMPT,
    DEFAULT_PLAN_MODE_INSTRUCTIONS,
    DEFAULT_VERIFY_FAIL_PREFIX,
    VazirConfig,
)
from vazir.core.security import resolve_inside
from vazir.tools.fs import find_python_symbol_span, read_file, read_source

if TYPE_CHECKING:
    from vazir.agent.loop import AgentState

_NOTE_HINT = (
    "When you learn a durable project fact (convention, architecture decision, gotcha), "
    "propose it with add_note before the final answer. The user approves every note; "
    "do not repeat a rejected one."
)


def build_system_prompt(
    root: Path,
    config: VazirConfig,
    extensions: ExtensionRegistry,
    *,
    prompt_mode: str = "",
    plan_mode: bool = False,
    access_level: str = "repo",
    include_notes: bool = True,
) -> str:
    parts: List[str] = [
        DEFAULT_CLI_SYSTEM_PROMPT,
        f"[ENVIRONMENT]\nOS: {sys.platform} | Python: {sys.executable}",
    ]
    mode = (prompt_mode or config.prompts.active_prompt).lower()
    custom = config.prompts.custom_prompt.strip()
    if mode == "custom" and custom:
        parts.append(f"[USER INSTRUCTIONS]\n{custom}")
    repo_rules = repo_rules_block(root).strip()
    if repo_rules:
        parts.append(repo_rules)
    ext_ctx = extension_context_block(extensions).strip()
    if ext_ctx:
        parts.append(ext_ctx)
    skills_idx = skills_index_block(extensions).strip()
    if skills_idx:
        parts.append(skills_idx)
    if config.project.notes_enabled:
        if include_notes:
            notes = notes_block(root).strip()
            if notes:
                parts.append(notes)
        parts.append(_NOTE_HINT)
    if access_level != "repo":
        parts.append(f"[ACCESS LEVEL: {access_level}]")
    if plan_mode:
        parts.append(DEFAULT_PLAN_MODE_INSTRUCTIONS)
    return "\n\n".join(parts)


def build_auto_context(root: Path, config: VazirConfig) -> str:
    try:
        if root == Path.home().resolve():
            return ""
    except OSError:
        pass
    entries, _ = collect_files(
        root,
        all_files=False,
        ignore_dirs=config.project.ignore_dirs,
        ignore_files=config.project.ignore_files,
        max_files=500,
    )
    if not entries:
        return ""
    tree_map = render_code_map(root, entries, depth=2)
    if len(tree_map) > 3500:
        head = tree_map[:3500]
        if "\n" in head:
            head = head.rsplit("\n", 1)[0]
        tree_map = head + "\n... (карта сокращена)"
    return f"[AUTO CONTEXT MAP (depth=2)]\n{tree_map}"


def expand_file_mentions(root: Path, text: str) -> str:
    """Подкладывает содержимое/скелеты файлов (включая @path:L1-L2 и @path#Symbol) в текст задачи."""
    matches = re.findall(
        r'(?<!\w)@([A-Za-z0-9_.\-/\\]+(?::L?\d+(?:-L?\d+)?)?(?:#[A-Za-z0-9_.]+)?)',
        text,
    )
    if not matches:
        return text
    seen: set[str] = set()
    blocks: List[str] = []
    for raw in matches:
        token = raw.rstrip(".,;:!?)\"'`")
        sym_name = ""
        line_start: Optional[int] = None
        line_end: Optional[int] = None
        if "#" in token:
            token, sym_name = token.split("#", 1)
        m_lines = re.match(r'^(.+?):L?(\d+)(?:-L?(\d+))?$', token)
        if m_lines:
            rel_clean = m_lines.group(1)
            line_start = max(1, int(m_lines.group(2)))
            line_end = max(line_start, int(m_lines.group(3))) if m_lines.group(3) else line_start
        else:
            rel_clean = token
        target = resolve_inside(root, rel_clean)
        if target is None or not target.is_file():
            continue
        norm = target.relative_to(root).as_posix()
        dedup_key = f"{norm}:{line_start or ''}..{line_end or ''}#{sym_name}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        try:
            src = read_source(target)
        except (OSError, ValueError):
            continue
        label = norm
        if sym_name and target.suffix.lower() == ".py":
            span = find_python_symbol_span(src, sym_name)
            if span is not None:
                line_start, line_end = span
                label = f"{norm}#{sym_name} (L{line_start}-L{line_end})"
        if line_start is not None:
            ok, body = read_file(root, norm, line_start, line_end, max_lines=400)
            content = body if ok else src
            if not sym_name:
                label = f"{norm}:L{line_start}" + (f"-L{line_end}" if line_end and line_end != line_start else "")
        elif len(src) <= 12_000:
            ok, body = read_file(root, norm)
            content = body if ok else src
        else:
            content = UniversalSkeletonExtractor.extract(src, target)
        blocks.append(f"[ATTACHED FILE: {label}]\n{content}")
    if not blocks:
        return text
    return text + "\n\n" + "\n\n".join(blocks)


def _compact_modified_file_read(root: Path, messages: List[LLMMessage], idx: int, modified_set: set[str]) -> bool:
    """Если сообщение — длинный read_file по редактируемому файлу, сжимает его в скелет вместо полного удаления."""
    m = messages[idx]
    if m.role != "tool" or m.name != "read_file" or len(m.content) <= 500 or not modified_set:
        return False
    first_ln = m.content.splitlines()[0] if m.content else ""
    if not first_ln.startswith("# "):
        return False
    rel = first_ln[2:].split(" (", 1)[0].strip()
    if rel not in modified_set:
        return False
    target = resolve_inside(root, rel)
    if target is None or not target.is_file():
        return False
    try:
        skel = UniversalSkeletonExtractor.extract(read_source(target), target)
    except (OSError, ValueError):
        return False
    if len(skel) + 60 < len(m.content):
        m.content = f"[compacted to skeleton for active file {rel}]\n{skel}"
        return True
    return False


def compact_history(
    state: "AgentState",
    router: ModelRouter,
    lock: threading.RLock,
) -> Tuple[bool, str]:
    """Ручное сжатие истории сессии (/compact) через fast-модель или усечение tool-выводов."""
    msgs = state.messages
    if len(msgs) <= 3:
        return True, "История и так компактна — сжимать нечего."
    before_tok = _history.messages_tokens(msgs)
    compacted_tools = 0
    for idx in range(1, len(msgs)):
        if msgs[idx].role == "tool" and len(msgs[idx].content) > 200:
            msgs[idx].content = "[previous tool output compacted]"
            compacted_tools += 1

    summary_used = False
    if len(msgs) > 6:
        cut_end = max(2, len(msgs) - 2)
        while cut_end > 2 and cut_end < len(msgs) and msgs[cut_end].role == "tool":
            cut_end -= 1
        if cut_end > 2:
            to_summarize = msgs[1:cut_end]
            chunks = _history.format_chunk_for_summary(to_summarize)
            if chunks and router.fast_models():
                structured_prompt = (
                    "Goal, Decisions, Modified Files, Errors/Blockers, Next Step:\n"
                    + "\n".join(chunks)
                )
                summary = router.summarize_history(structured_prompt)
                if summary:
                    note = LLMMessage(role="user", content=f"[Сводка ранних шагов (/compact)]\n{summary}")
                    del msgs[1:cut_end]
                    _history.sanitize_tool_pairs(msgs)
                    msgs.insert(1, note)
                    summary_used = True
    after_tok = _history.messages_tokens(msgs)
    with lock:
        state.read_cache.clear()
    mode = "суммаризация fast-моделью" if summary_used else f"усечено tool-выводов: {compacted_tools}"
    return True, f"Контекст сжат ({mode}): ~{before_tok} -> ~{after_tok} токенов."


def trim_history(
    root: Path,
    messages: List[LLMMessage],
    state: Optional["AgentState"],
    router: ModelRouter,
    raw_budget: int,
    lock: threading.RLock,
    *,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """Сжимает старые tool-выводы и ходы с сохранением исходной задачи и целостности tool_calls."""
    if raw_budget <= 0:
        return

    tool_tokens = _history.tools_tokens(tools)
    budget = raw_budget
    if tool_tokens > 0 and raw_budget > tool_tokens + 512:
        budget = raw_budget - tool_tokens
    if raw_budget > tool_tokens + 2048:
        budget -= min(1024, budget // 8)

    if _history.messages_tokens(messages) <= budget:
        return

    trimmed = False
    keep_tail = 4
    cutoff = max(1, len(messages) - keep_tail)
    modified_set = set(state.modified_files) if state is not None else set()

    # 1. Сначала сжимаем эпемерный шум (update_plan, поиск и неактивные read-выводы).
    for idx in range(1, cutoff):
        m = messages[idx]
        if m.role != "tool" or len(m.content) <= 200:
            continue
        if m.name == "read_file" and _compact_modified_file_read(root, messages, idx, modified_set):
            trimmed = True
        else:
            messages[idx].content = "[previous tool output omitted to fit context budget]"
            trimmed = True
        if _history.messages_tokens(messages) <= budget:
            if state is not None:
                with lock:
                    state.read_cache.clear()
            return

    removed_chunks: List[str] = []
    while len(messages) > 3 and _history.messages_tokens(messages) > budget:
        genuine_user_indices = [
            i for i, m in enumerate(messages[1:], 1)
            if m.role == "user" and not m.content.startswith(DEFAULT_VERIFY_FAIL_PREFIX)
        ]
        if len(genuine_user_indices) >= 2:
            chunk = messages[genuine_user_indices[0]:genuine_user_indices[1]]
            removed_chunks.extend(_history.format_chunk_for_summary(chunk))
            del messages[genuine_user_indices[0]:genuine_user_indices[1]]
            trimmed = True
            continue

        step_start = 2 if (len(messages) > 2 and messages[1].role == "user") else 1
        if step_start >= len(messages) - 1:
            break
        if messages[step_start].role == "user":
            step_end = step_start + 1
        else:
            step_end = step_start + 1
            while step_end < len(messages) and messages[step_end].role == "tool":
                step_end += 1
        if step_end >= len(messages):
            break
        chunk = messages[step_start:step_end]
        removed_chunks.extend(_history.format_chunk_for_summary(chunk))
        del messages[step_start:step_end]
        trimmed = True

    if _history.messages_tokens(messages) > budget:
        for idx in range(1, len(messages)):
            if messages[idx].role == "tool" and len(messages[idx].content) > 400:
                messages[idx].content = messages[idx].content[:350] + "\n... [truncated to fit context budget]"
                trimmed = True
                if _history.messages_tokens(messages) <= budget:
                    break

    _history.sanitize_tool_pairs(messages)

    if removed_chunks and router.fast_models():
        remaining_tokens = budget - _history.messages_tokens(messages) - 16
        if remaining_tokens > 10:
            summary = router.summarize_history("\n".join(removed_chunks))
            if summary:
                max_summary_chars = max(60, int(remaining_tokens * 3.0))
                if len(summary) > max_summary_chars:
                    summary = summary[:max_summary_chars].rstrip() + "..."
                note = LLMMessage(role="user", content=f"[Сводка ранних шагов (fast model)]\n{summary}")
                if len(messages) > 1 and messages[1].role == "user":
                    messages[1].content = f"{note.content}\n\n{messages[1].content}"
                else:
                    messages.insert(1, note)

    if trimmed and state is not None:
        with lock:
            state.read_cache.clear()
