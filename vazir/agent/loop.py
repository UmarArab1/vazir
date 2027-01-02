"""Главный автономный ReAct-цикл: LLM (stream) -> Tool Call -> Diff -> LSP -> Verification."""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from vazir.agent import context_manager as _ctx_mgr
from vazir.agent import history as _history
from vazir.agent.router import LLMMessage, ModelRouter, TaskCancelled, ToolCall
from vazir.agent.subagents import is_read_only_subagent_call
from vazir.agent.tool_registry import dispatch_registered_tool
from vazir.agent.tool_schemas import (
    FULL_CONTROL_TOOLS as _FULL_CONTROL_TOOLS,
    HOST_READ_TOOLS as _HOST_READ_TOOLS,
    PARALLEL_READ_TOOLS as _PARALLEL_READ_TOOLS,
    TOOL_SCHEMAS,
    TOOL_TO_TOOLSET as _TOOL_TO_TOOLSET,
    WRITE_TOOLS as _WRITE_TOOLS,
)
from vazir.context.extensions import ExtensionRegistry, load_extensions_registry, run_hooks
from vazir.context.mapper import estimate_tokens
from vazir.context.notes import notes_block
from vazir.core.config import (
    DEFAULT_CLI_SYSTEM_PROMPT,
    DEFAULT_LOOP_HINT,
    DEFAULT_VERIFY_FAIL_PREFIX,
    SHELL_META,
    HookRule,
    VazirConfig,
)
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside
from vazir.tools.fs import compute_diff, find_python_symbol_span, preview_patch, read_source
from vazir.tools.lsp import LSPManager
from vazir.tools.mcp import MCPManager
from vazir.tools.runner import ExecutionRunner
from vazir.tools.system import BackgroundTaskManager


_VERIFY_FAIL_PREFIX = DEFAULT_VERIFY_FAIL_PREFIX
_MAX_VERIFY_RETRIES = 3
_LOOP_WINDOW_SIZE = 8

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
    images: List[Dict[str, str]] = field(default_factory=list)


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
    thinking_level: str = ""
    active_model: Optional[str] = None
    selection_mode: str = ""
    confirm_edits: Optional[bool] = None
    steering_queue: List[str] = field(default_factory=list)
    plan_mode: bool = False
    plan_items: List[Dict[str, str]] = field(default_factory=list)
    enabled_toolsets: Set[str] = field(default_factory=set)
    untrusted_external: bool = False
    active_adversarial_lock: bool = False
    adversarial_mode: Optional[bool] = None
    total_cost_usd: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cached_tokens: int = 0
    total_thinking_tokens: int = 0
    cost_by_model: Dict[str, float] = field(default_factory=dict)
    total_steps: int = 0
    last_steps: int = 0
    last_input_tokens: int = 0
    last_output_tokens: int = 0
    last_cached_tokens: int = 0
    last_thinking_tokens: int = 0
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
        mcp: Optional[MCPManager] = None,
        extensions: Optional[ExtensionRegistry] = None,
        trust_project_extensions: bool = False,
        on_event: Optional[Callable[[str, str], None]] = None,
        on_token: Optional[Callable[[str], None]] = None,
        on_thinking: Optional[Callable[[str], None]] = None,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        edit_confirm_fn: Optional[Callable[[str, str], str]] = None,
        ask_fn: Optional[Callable[[str, List[str]], str]] = None,
        auto_confirm: bool = False,
        confirm_edits: Optional[bool] = None,
        plan_mode: bool = False,
        access_level: Optional[str] = None,
        close_lsp_on_finish: bool = True,
        close_mcp_on_finish: Optional[bool] = None,
        depth: int = 0,
        tier_override: Optional[str] = None,
        model_override: Optional[str] = None,
        allowed_tools: Optional[Set[str]] = None,
        agent_label: str = "",
        custom_system_prompt: Optional[str] = None,
        write_scope_prefixes: Optional[Tuple[str, ...]] = None,
        command_prefixes_override: Optional[Tuple[str, ...]] = None,
    ) -> None:
        self.root = root.resolve()
        self.config = config
        self.router = router or ModelRouter(
            config.models,
            thinking_level=config.thinking_level,
            cooldown_sec=config.cooldown_sec,
        )
        self.lsp = lsp or LSPManager(self.root)
        self.trust_project_extensions = trust_project_extensions
        self.extensions = (
            extensions
            if extensions is not None
            else load_extensions_registry(self.root, trust_project_extensions=trust_project_extensions)
        )
        merged_mcp = {**self.extensions.mcp_servers, **self.config.mcp_servers}
        self.mcp = mcp if mcp is not None else MCPManager(self.root, merged_mcp)
        self.on_event = on_event
        self.on_token = on_token
        self.on_thinking = on_thinking
        self.confirm_fn = confirm_fn
        self.edit_confirm_fn = edit_confirm_fn
        self.ask_fn = ask_fn
        self.auto_confirm = auto_confirm
        self.confirm_edits = config.project.confirm_edits if confirm_edits is None else confirm_edits
        self.plan_mode = plan_mode
        self.access_level = access_level or config.project.access_level
        self.bg_tasks = BackgroundTaskManager()
        self.close_lsp_on_finish = close_lsp_on_finish
        self.close_mcp_on_finish = close_lsp_on_finish if close_mcp_on_finish is None else close_mcp_on_finish
        self.depth = depth
        self.tier_override = tier_override
        self.model_override = model_override
        self.allowed_tools = set(allowed_tools) if allowed_tools is not None else None
        self.agent_label = agent_label
        self.custom_system_prompt = custom_system_prompt
        self.write_scope_prefixes = tuple(
            p.replace("\\", "/").strip("/") + "/" for p in write_scope_prefixes if str(p).strip()
        ) if write_scope_prefixes else None
        self.command_prefixes_override = tuple(
            str(p).strip() for p in command_prefixes_override if str(p).strip()
        ) if command_prefixes_override else None
        self._active_cancel_event: Optional[threading.Event] = None
        self._state_lock = threading.RLock()
        self._lsp_lock = threading.Lock()
        self._trusted_hook_hashes: set[str] = set()

    def reload_extensions(self) -> None:
        """Перезагружает навыки, команды, расширения и MCP-серверы с диска."""
        self.extensions = load_extensions_registry(
            self.root, trust_project_extensions=self.trust_project_extensions
        )
        merged_mcp = {**self.extensions.mcp_servers, **self.config.mcp_servers}
        self.mcp.reset(merged_mcp)

    def _all_hooks(self) -> List[HookRule]:
        return [*self.extensions.hooks, *self.config.hooks]

    def _emit(self, kind: str, message: str) -> None:
        if self.on_event is not None:
            self.on_event(kind, message)

    def steer(self, state: AgentState, note: str) -> bool:
        """Добавляет корректирующее сообщение пользователя в очередь текущего цикла (mid-turn steering)."""
        clean = note.strip()
        if not clean:
            return False
        with self._state_lock:
            state.steering_queue.append(clean)
        return True

    def _drain_steering(self, state: AgentState) -> int:
        with self._state_lock:
            if not state.steering_queue:
                return 0
            notes = list(state.steering_queue)
            state.steering_queue.clear()
            for txt in notes:
                state.messages.append(LLMMessage(
                    role="user",
                    content=f"[USER STEERING — скорректируй текущую работу]\n{txt}",
                ))
        for txt in notes:
            self._emit("steering", txt)
        return len(notes)

    def _choose_smart_tier(
        self,
        state: AgentState,
        *,
        step_idx: int,
        verify_fail_streak: int,
        last_step_escalate: bool,
    ) -> str:
        """Выбирает tier в режиме smart: разведка на fast, план/правки/ошибки на primary."""
        if self._is_plan_mode(state) or verify_fail_streak > 0 or last_step_escalate:
            return "primary"
        if step_idx == 1 and not state.modified_files:
            return "fast"
        return "fast" if not state.modified_files else "primary"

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
        if name == "read_files":
            items = args.get("files") or []
            return f"Пакетное чтение ({len(items)} файлов)"
        if name == "replace_symbol":
            return f"Замена символа {args.get('symbol', '')} в {args.get('path', '')}"
        if name == "git_status":
            return "git status"
        if name == "git_diff":
            p = args.get("path") or ""
            return "git diff" + (f" ({p})" if p else "")
        if name == "git_log":
            return f"git log (n={args.get('count', 10)})"
        if name == "get_symbols":
            return f"Символы {args.get('path', '')}"
        if name == "find_definition":
            return f"Определение {args.get('path', '')}:{args.get('line', '')}"
        if name == "find_references":
            return f"Ссылки {args.get('path', '')}:{args.get('line', '')}"
        if name == "check_file":
            return f"LSP-проверка {args.get('path', '')}"
        if name == "update_plan":
            return f"Обновление плана ({len(args.get('items') or [])} шагов)"
        if name == "ask_user":
            return f"Вопрос: {str(args.get('question', ''))[:60]}"
        if name == "load_skill":
            return f"Навык {args.get('name', '')}"
        if name == "http_request":
            method = str(args.get("method", "GET") or "GET").upper()
            return f"HTTP {method} {args.get('url', '')}"
        if name == "web_fetch":
            return f"Загрузка веб-страницы: {args.get('url', '')}"
        if name == "start_background":
            return f"Старт процесса: {args.get('command', '')}"
        if name == "task_output":
            return f"Логи {args.get('task_id', '')}"
        if name == "port_probe":
            return f"Проверка TCP {args.get('host', '')}:{args.get('port', '')}"
        if name == "listening_ports":
            return "Слушаемые порты"
        if name == "screen_capture":
            return "Снимок экрана"
        if name == "ui_tree":
            return "UI-дерево окон"
        if name == "run_subagent":
            return f"Субагент [{args.get('role', 'explorer')}]: {str(args.get('task', ''))[:60]}"
        if name in ("gh_issue", "gh_pr"):
            return f"GitHub {name} #{args.get('number', '')}"
        if name == "gh_run":
            return f"GitHub Actions {args.get('run_id') or args.get('branch') or 'latest'}"
        if name in ("gh_list", "gh_search", "gh_blob", "gh_alerts", "gh_create_pr", "gh_comment", "gh_post_review"):
            return f"GitHub {name}"
        if name.startswith("mcp_"):
            return f"MCP {name}"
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
        if tc.name in ("write_file", "apply_patch", "replace_symbol", "move_file", "delete_file"):
            extra = f" · {result.lsp_summary}" if result.lsp_summary else ""
            return f"Готово: {result.modified_path or args.get('path', '')}{extra}"
        if tc.name == "run_command":
            return "Команда выполнена"
        if tc.name == "read_files":
            return "Файлы прочитаны"
        if tc.name == "update_plan":
            return "План обновлён"
        if tc.name == "ask_user":
            return "Ответ получен"
        if tc.name == "load_skill":
            return f"Навык загружен: {args.get('name', '')}"
        if tc.name == "http_request":
            m_st = re.search(r'(?:HTTP(?:/\d\.\d)?|status|код)[\s:=]*([1-5]\d{2})', result.output, re.IGNORECASE)
            if not m_st:
                m_st = re.search(r'\b([1-5]\d{2})\b', result.output[:120])
            status_str = m_st.group(1) if m_st else "OK"
            m_ms = re.search(r'(\d+(?:\.\d+)?)\s*(?:ms|мс)', result.output, re.IGNORECASE)
            ms_str = f" ({m_ms.group(1)} мс)" if m_ms else ""
            return f"HTTP {status_str}{ms_str}"
        if tc.name == "web_fetch":
            words = len(result.output.split())
            if words >= 1000:
                w_label = f"{words / 1000:.1f}k"
            else:
                w_label = str(words)
            return f"Страница прочитана ({w_label} слов)"
        if tc.name == "start_background":
            cmd_txt = str(args.get("command", ""))
            m_id = re.search(r'(bg_\w+|task_\w+)', result.output)
            if not m_id:
                m_id = re.search(r'id[=:\s]+([A-Za-z0-9_\-]+)', result.output, re.IGNORECASE)
            m_pid = re.search(r'pid[=:\s]+(\d+)', result.output, re.IGNORECASE)
            tid = m_id.group(1) if m_id else "?"
            pid_s = f" (pid={m_pid.group(1)})" if m_pid else ""
            return f"Фон: {cmd_txt} -> id={tid}{pid_s}"
        if tc.name == "task_output":
            return "Логи получены"
        if tc.name == "port_probe":
            return f"TCP {args.get('host', '')}:{args.get('port', '')} -> OK"
        if tc.name == "listening_ports":
            p_lines = [ln for ln in result.output.splitlines() if ln.strip() and re.search(r'\d+', ln)]
            count = len(p_lines)
            if count > 0 and any(h in p_lines[0].lower() for h in ("proto", "local", "порт", "listening", "найдено")):
                count = max(0, count - 1)
            return f"Найдено {count} портов"
        if tc.name == "screen_capture":
            m_dim = re.search(r'(\d{2,5})\s*[xх×]\s*(\d{2,5})', result.output)
            if m_dim:
                return f"Скриншот сделан ({m_dim.group(1)} x {m_dim.group(2)})"
            return "Скриншот сделан"
        if tc.name == "ui_tree":
            w_lines = [ln for ln in result.output.splitlines() if ln.strip() and not ln.startswith((" ", "\t"))]
            return f"Найдено {len(w_lines)} окон"
        if tc.name.startswith("mcp_"):
            return f"MCP {tc.name}: OK"
        return f"{tc.name}: OK"

    def _is_plan_mode(self, state: Optional[AgentState] = None) -> bool:
        return bool(self.plan_mode or (state is not None and state.plan_mode))

    def _is_parallel_read_tool(self, tool_name: str, args: Any = None) -> bool:
        if tool_name == "run_subagent":
            return is_read_only_subagent_call(self, args)
        if tool_name in _PARALLEL_READ_TOOLS:
            return True
        return self.mcp.has_tool(tool_name) and self.mcp.is_read_only_tool(tool_name)

    def _active_tool_schemas(self, state: Optional[AgentState] = None) -> List[Dict[str, Any]]:
        plan_mode = self._is_plan_mode(state)
        enabled_sets: Set[str] = set(state.enabled_toolsets) if state is not None else set()
        if self.access_level in ("host-read", "full-control"):
            enabled_sets.update(("system", "desktop"))
        schemas: List[Dict[str, Any]] = []
        for schema in TOOL_SCHEMAS:
            fn_name = str((schema.get("function") or {}).get("name") or "")
            if self.allowed_tools is not None and fn_name not in self.allowed_tools:
                continue
            if self.depth >= 1 and fn_name == "run_subagent":
                continue
            if plan_mode and fn_name in _WRITE_TOOLS:
                continue
            if fn_name in _HOST_READ_TOOLS and self.access_level not in ("host-read", "full-control"):
                continue
            if fn_name in _FULL_CONTROL_TOOLS and self.access_level != "full-control":
                continue
            if fn_name == "service_control" and self.access_level not in ("host-read", "full-control"):
                continue
            if fn_name == "ask_user" and self.ask_fn is None:
                continue
            if fn_name == "load_skill" and not self.extensions.skills:
                continue
            toolset = _TOOL_TO_TOOLSET.get(fn_name)
            if toolset and toolset not in enabled_sets and self.allowed_tools is None:
                continue
            schemas.append(schema)
        if self.mcp.servers:
            mcp_schemas = self.mcp.discover_tools(
                auto_confirm=self.auto_confirm,
                confirm_fn=self.confirm_fn,
            )
            for ms in mcp_schemas:
                m_name = (ms.get("function") or {}).get("name", "")
                if plan_mode and not self.mcp.is_read_only_tool(m_name):
                    continue
                schemas.append(ms)
        return schemas

    @staticmethod
    def _format_plan_items(items: List[Dict[str, str]]) -> str:
        icons = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]"}
        return "\n".join(
            f"{icons.get(str(it.get('status', 'pending')), '[ ]')} {it.get('text', '')}"
            for it in items
        )

    def _build_system_prompt(self, state: Optional[AgentState] = None, *, include_notes: bool = True) -> str:
        base = _ctx_mgr.build_system_prompt(
            self.root,
            self.config,
            self.extensions,
            prompt_mode=state.prompt_mode if state and state.prompt_mode else self.config.prompts.active_prompt,
            plan_mode=self._is_plan_mode(state),
            access_level=self.access_level,
            include_notes=include_notes,
        )
        if self.custom_system_prompt:
            base = f"{base}\n\n[SUBAGENT ROLE: {self.agent_label or 'subagent'}]\n{self.custom_system_prompt}"
        elif self.depth == 0 and self.extensions.agents:
            idx_lines = ["AVAILABLE SUBAGENT PROFILES (pass role=<name> to run_subagent):"]
            for aname, prof in sorted(self.extensions.agents.items()):
                idx_lines.append(f"- {aname}: {prof.description}")
            base = f"{base}\n\n" + "\n".join(idx_lines)
        return base

    def refresh_system_prompt(self, state: AgentState) -> None:
        """Обновляет system-сообщение при смене режима без лишней инвалидации Prompt Cache из-за заметок."""
        has_sys = bool(state.messages and state.messages[0].role == "system")
        prompt_text = self._build_system_prompt(state, include_notes=not has_sys)
        if has_sys:
            cur = state.messages[0].content
            if cur != prompt_text:
                # Сохраняем исходный блок заметок в system[0], если они не менялись структурно.
                if "PROJECT NOTES (.ai/NOTES.md):" in cur and "PROJECT NOTES (.ai/NOTES.md):" not in prompt_text:
                    prompt_text = self._build_system_prompt(state, include_notes=True)
                state.messages[0].content = prompt_text
        else:
            state.messages.insert(0, LLMMessage(role="system", content=prompt_text))

    def _build_auto_context(self) -> str:
        return _ctx_mgr.build_auto_context(self.root, self.config)

    def expand_file_mentions(self, text: str) -> str:
        """Подкладывает содержимое/скелеты файлов (включая @path:L1-L2 и @path#Symbol) в текст задачи."""
        return _ctx_mgr.expand_file_mentions(self.root, text)

    @staticmethod
    def _find_python_symbol_span(source: str, symbol: str) -> Optional[Tuple[int, int]]:
        """Находит диапазон строк (1-based, inclusive) для top-level символа или Class.method."""
        return find_python_symbol_span(source, symbol)

    def _preview_replace_symbol_diff(self, old_text: str, norm: str, symbol: str, replacement: str) -> str:
        span = self._find_python_symbol_span(old_text, symbol)
        if span is not None:
            lines = old_text.splitlines()
            start_ln, end_ln = span
            rep_lines = replacement.splitlines()
            new_lines = lines[: start_ln - 1] + rep_lines + lines[end_ln:]
            new_text = "\n".join(new_lines)
            if old_text.endswith("\n"):
                new_text += "\n"
            return compute_diff(old_text, new_text, norm)
        added = "\n".join(f"+{ln}" for ln in replacement.splitlines())
        return f"--- a/{norm}\n+++ b/{norm} (replace_symbol: {symbol})\n{added}\n"

    def _is_adversarial_test_path(self, rel: str) -> bool:
        norm = self._norm_rel(rel).replace("\\", "/").lstrip("./")
        raw_norm = str(rel or "").replace("\\", "/").lstrip("./")
        adv_dir = (self.config.project.adversarial_test_dir or "tests/adversarial").replace("\\", "/").strip("/")
        adv_prefix = f"{adv_dir}/"
        for cand in (norm, raw_norm):
            low = cand.lower()
            if low.startswith(adv_prefix.lower()) or f"/{adv_prefix.lower()}" in low:
                return True
            if "tests/adversarial/" in low or "test_redteam_" in low:
                return True
        return False

    def _check_adversarial_guard(self, call: ToolCall, state: Optional[AgentState]) -> Optional[str]:
        name = call.name
        args = call.arguments if isinstance(call.arguments, dict) else {}
        write_names = ("apply_patch", "write_file", "replace_symbol", "delete_file", "move_file")
        if state is not None and state.active_adversarial_lock and name in write_names:
            paths_to_check = [str(args.get("path", "") or "")]
            if name == "move_file" and args.get("to"):
                paths_to_check.append(str(args.get("to", "") or ""))
            for p in paths_to_check:
                if p and self._is_adversarial_test_path(p):
                    return "Modifying adversarial test files is forbidden. Fix the production code to satisfy the test requirements."

        if self.write_scope_prefixes is not None and name in write_names:
            paths_to_check = [str(args.get("path", "") or "")]
            if name == "move_file" and args.get("to"):
                paths_to_check.append(str(args.get("to", "") or ""))
            for p in paths_to_check:
                norm = self._norm_rel(p).replace("\\", "/").lstrip("./")
                if not any(norm.lower().startswith(pref.lower()) for pref in self.write_scope_prefixes):
                    allowed_str = ", ".join(self.write_scope_prefixes)
                    return f"Операция {name} для роли {self.agent_label or 'subagent'} разрешена строго внутри: {allowed_str}"

        if self.command_prefixes_override is not None and name == "run_command":
            cmd = str(args.get("command", "") or "").strip()
            if not cmd or SHELL_META.search(cmd) or not any(
                cmd == pref or cmd.startswith(pref + " ") for pref in self.command_prefixes_override
            ):
                return (
                    f"Роль {self.agent_label or 'subagent'} может запускать только тест-раннеры "
                    f"({', '.join(self.command_prefixes_override[:6])})."
                )
        return None

    def _preview_edit(self, tc: ToolCall, state: Optional[AgentState] = None) -> Tuple[bool, str, str]:
        """Возвращает (нужно_ли_подтверждение, заголовок, diff) перед изменением файла."""
        if self._check_adversarial_guard(tc, state) is not None:
            return False, "", ""
        args = tc.arguments if isinstance(tc.arguments, dict) else {}
        rel = str(args.get("path", ""))
        if resolve_inside(self.root, rel) is None:
            return False, "", ""
        norm = self._norm_rel(rel)
        if tc.name == "write_file":
            old_text = self._snapshot_text(rel) or ""
            new_text = str(args.get("content", "")).replace("\r\n", "\n")
            return True, f"write_file: {norm}", compute_diff(old_text, new_text, norm)
        if tc.name == "delete_file":
            old_text = self._snapshot_text(rel)
            if old_text is None:
                return False, "", ""
            return True, f"delete_file: {norm}", compute_diff(old_text, "", norm)
        if tc.name == "move_file":
            dst_raw = str(args.get("to", ""))
            if resolve_inside(self.root, dst_raw) is None:
                return False, "", ""
            dst = self._norm_rel(dst_raw)
            return True, f"move_file: {norm} -> {dst}", f"--- a/{norm}\n+++ b/{dst}\n"
        if tc.name == "replace_symbol":
            old_text = self._snapshot_text(rel)
            if old_text is None:
                return False, "", ""
            symbol = str(args.get("symbol", ""))
            replacement = str(args.get("replacement", "")).replace("\r\n", "\n")
            diff = self._preview_replace_symbol_diff(old_text, norm, symbol, replacement)
            return True, f"replace_symbol: {norm} ({symbol})", diff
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
        return _history.messages_tokens(messages)

    @staticmethod
    def _tools_tokens(tools: Optional[List[Dict[str, Any]]]) -> int:
        return _history.tools_tokens(tools)

    @staticmethod
    def _format_chunk_for_summary(chunk: List[LLMMessage]) -> List[str]:
        return _history.format_chunk_for_summary(chunk)

    @staticmethod
    def _sanitize_tool_pairs(messages: List[LLMMessage]) -> None:
        """Удаляет осиротевшие role='tool' сообщения, потерявшие свой assistant(tool_calls)."""
        _history.sanitize_tool_pairs(messages)

    def _effective_context_budget(self) -> int:
        global_budget = self.config.budget.max_context_tokens
        model_win = self.router.active_context_window()
        if model_win is not None and model_win > 0:
            return min(global_budget, model_win) if global_budget > 0 else model_win
        return global_budget

    def compact_history(self, state: AgentState) -> Tuple[bool, str]:
        """Ручное сжатие истории сессии (/compact) через fast-модель или усечение tool-выводов."""
        return _ctx_mgr.compact_history(state, self.router, self._state_lock)

    def _trim_history(
        self,
        messages: List[LLMMessage],
        state: Optional[AgentState] = None,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Сжимает старые tool-выводы и ходы с сохранением исходной задачи и целостности tool_calls."""
        _ctx_mgr.trim_history(
            self.root,
            messages,
            state,
            self.router,
            self._effective_context_budget(),
            self._state_lock,
            tools=tools,
        )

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

    def _invalidate_file_cache(self, state: Optional[AgentState], rel: str) -> None:
        if state is None:
            return
        with self._state_lock:
            state.file_read_versions.pop(rel, None)
            for key in [k for k in state.read_cache if k[0] == rel]:
                state.read_cache.pop(key, None)

    def _safe_dispatch(
        self,
        call: ToolCall,
        *,
        state: Optional[AgentState] = None,
        step_idx: int = 0,
    ) -> ToolResult:
        try:
            return self.dispatch_tool(call, state=state, step_idx=step_idx)
        except (TaskCancelled, KeyboardInterrupt):
            raise
        except Exception as exc:
            return ToolResult(
                name=call.name,
                ok=False,
                output=f"Внутренняя ошибка инструмента {call.name}: {exc}",
            )

    def dispatch_tool(
        self,
        call: ToolCall,
        *,
        state: Optional[AgentState] = None,
        step_idx: int = 0,
    ) -> ToolResult:
        """Исполняет один инструмент через ToolRegistry, строит diff и запускает LSP."""
        args = call.arguments if isinstance(call.arguments, dict) else {}
        name = call.name
        eff_auto_confirm = self.auto_confirm and not (state is not None and state.untrusted_external)

        if self._is_plan_mode(state) and name in _WRITE_TOOLS:
            return ToolResult(
                name=name,
                ok=False,
                output="Режим /plan (read-only): изменение файлов отключено. Выключите /plan off для правок.",
            )

        guard_err = self._check_adversarial_guard(call, state)
        if guard_err is not None:
            return ToolResult(name=name, ok=False, output=guard_err)

        hooks = self._all_hooks()
        pre_hook_notes = ""
        if hooks:
            h_ok, h_msg = run_hooks(
                hooks,
                "PreToolUse",
                name,
                args,
                self.root,
                auto_confirm=self.auto_confirm,
                confirm_fn=self.confirm_fn,
                trusted_hashes=self._trusted_hook_hashes,
            )
            if not h_ok:
                return ToolResult(name=name, ok=False, output=f"Отклонено хуком PreToolUse: {h_msg}")
            pre_hook_notes = h_msg

        outcome = dispatch_registered_tool(
            self,
            call,
            state=state,
            step_idx=step_idx,
            eff_auto=eff_auto_confirm,
        )
        ok = outcome.ok
        out = outcome.output
        modified = outcome.modified_path
        diff_text = outcome.diff_text
        images = outcome.images

        if pre_hook_notes:
            out = f"{out}\n\n[PreToolUse hook]\n{pre_hook_notes}"

        if ok and hooks:
            post_ok, post_msg = run_hooks(
                hooks,
                "PostToolUse",
                name,
                args,
                self.root,
                auto_confirm=self.auto_confirm,
                confirm_fn=self.confirm_fn,
                trusted_hashes=self._trusted_hook_hashes,
            )
            if not post_ok:
                ok = False
                out = f"{out}\n\n[PostToolUse hook blocked]\n{post_msg}"
            elif post_msg:
                out = f"{out}\n\n[PostToolUse hook]\n{post_msg}"

        if diff_text:
            self._emit("diff", diff_text)

        lsp_summary = ""
        if modified and name != "delete_file" and self.config.project.auto_lsp_check:
            with self._lsp_lock:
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
            images=images,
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
                denied_patterns=self.config.project.denied_command_patterns,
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
        ok, out = SafetyManager.rewind_to(self.root, cp_id)
        if ok:
            with self._state_lock:
                state.read_cache.clear()
                state.file_read_versions.clear()
        return ok, out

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
        start_cached = st.total_cached_tokens
        start_think = st.total_thinking_tokens
        task_steps = 0
        last_model = ""
        recent_sigs: List[Tuple[str, str, bool, str]] = []
        window_calls: List[Tuple[str, str]] = []
        fail_streak_map: Dict[Tuple[str, str], int] = {}
        verify_fail_streak = 0
        last_verify_out = ""
        last_step_escalate = False
        pending_tcs: List[ToolCall] = []
        completed_tcs = 0
        warned_budget = False
        self._active_cancel_event = cancel_event

        try:
            for step_idx in range(1, self.config.budget.max_steps + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelled("Задача остановлена пользователем.")
                self._drain_steering(st)
                if st.total_cost_usd >= self.config.budget.max_cost_usd:
                    msg = f"Остановлено: достигнут лимит бюджета (${self.config.budget.max_cost_usd:.2f})."
                    self._emit("budget", msg)
                    return msg, st

                active_tools = self._active_tool_schemas(st)
                self._trim_history(st.messages, state=st, tools=active_tools)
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

                # Подставляем динамический контекст (план и обновлённые заметки) в хвост запроса, не мутируя messages[0].
                req_messages = list(st.messages)
                tail_blocks: List[str] = []
                if self.config.project.notes_enabled and st.messages and "PROJECT NOTES (.ai/NOTES.md):" not in st.messages[0].content:
                    cur_notes = notes_block(self.root).strip()
                    if cur_notes:
                        tail_blocks.append(cur_notes)
                if st.plan_items:
                    tail_blocks.append("[CURRENT PLAN]\n" + self._format_plan_items(st.plan_items))
                if tail_blocks:
                    req_messages.append(LLMMessage(role="user", content="\n\n".join(tail_blocks)))

                self._emit("thinking_start", "")
                try:
                    chat_kw: Dict[str, Any] = {
                        "on_token": _token_hook if token_cb is not None else None,
                        "on_thinking": _thinking_hook if thinking_cb is not None else None,
                        "cancel_event": cancel_event,
                    }
                    eff_sel_mode = st.selection_mode or self.router.selection_mode
                    eff_model_ovr = self.model_override or st.active_model
                    eff_tier_ovr = self.tier_override
                    if not eff_tier_ovr and not eff_model_ovr and eff_sel_mode == "smart":
                        eff_tier_ovr = self._choose_smart_tier(
                            st,
                            step_idx=step_idx,
                            verify_fail_streak=verify_fail_streak,
                            last_step_escalate=last_step_escalate,
                        )
                    if eff_tier_ovr:
                        chat_kw["tier_override"] = eff_tier_ovr
                    if eff_model_ovr:
                        chat_kw["model_override"] = eff_model_ovr
                    if st.selection_mode and not eff_model_ovr and not eff_tier_ovr:
                        chat_kw["selection_mode_override"] = st.selection_mode
                    if st.thinking_level and st.thinking_level != "auto":
                        chat_kw["thinking_override"] = st.thinking_level
                    resp = self.router.chat_stream(
                        req_messages,
                        tools=active_tools,
                        **chat_kw,
                    )
                finally:
                    self._emit("thinking_end", "")
                if streamed_thinking:
                    self._emit("thinking_stream_end", "")
                if streamed_any:
                    self._emit("stream_end", "")
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelled("Задача остановлена пользователем.")

                # Скриншот уже передан и просмотрен моделью — очищаем base64, чтобы не слать его повторно.
                for prev_msg in st.messages:
                    if prev_msg.images:
                        prev_msg.images = []
                        prev_msg.content = f"[Скриншот экрана просмотрен на шаге {step_idx}]"

                task_steps += 1
                last_model = resp.model or resp.model_name
                think_tok = resp.thinking_tokens or (estimate_tokens(resp.thinking) if resp.thinking else 0)
                m_key = resp.model or resp.model_name or "unknown"
                with self._state_lock:
                    st.total_cost_usd += resp.cost_usd
                    st.total_input_tokens += resp.input_tokens
                    st.total_output_tokens += resp.output_tokens
                    st.total_cached_tokens += resp.cached_tokens
                    st.total_thinking_tokens += think_tok
                    st.cost_by_model[m_key] = st.cost_by_model.get(m_key, 0.0) + resp.cost_usd
                warn_ratio = self.config.budget.budget_warn_ratio
                if (
                    not warned_budget
                    and 0.0 < warn_ratio < 1.0
                    and self.config.budget.max_cost_usd > 0
                    and self.config.budget.max_cost_usd * warn_ratio <= st.total_cost_usd < self.config.budget.max_cost_usd
                ):
                    warned_budget = True
                    breakdown = ", ".join(
                        f"{m}: ${c:.4f}" for m, c in sorted(st.cost_by_model.items(), key=lambda kv: -kv[1]) if c > 0
                    )
                    extra = f" [{breakdown}]" if breakdown else ""
                    self._emit(
                        "budget",
                        f"Предупреждение: израсходовано ${st.total_cost_usd:.4f} "
                        f"из ${self.config.budget.max_cost_usd:.2f} ({int(warn_ratio * 100)}%+){extra}.",
                    )

                with self._state_lock:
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
                            verify_fail_streak += 1
                            same_verify_error = bool(last_verify_out and verify_out == last_verify_out)
                            last_verify_out = verify_out
                            if (
                                step_idx >= self.config.budget.max_steps
                                or verify_fail_streak >= _MAX_VERIFY_RETRIES
                                or (same_verify_error and verify_fail_streak >= 2)
                            ):
                                st.steps.append(step)
                                final_msg = (
                                    f"{resp.content}\n\n"
                                    f"[Verification failed — автоисправление остановлено]\n"
                                    f"{self._truncate(verify_out)}"
                                ).strip()
                                return final_msg, st
                            self._emit("verify_retry", verify_out)
                            st.messages.append(LLMMessage(
                                role="user",
                                content=f"{_VERIFY_FAIL_PREFIX}\n{self._truncate(verify_out)}",
                            ))
                            st.steps.append(step)
                            continue
                    hooks = self._all_hooks()
                    if hooks:
                        stop_ok, stop_msg = run_hooks(
                            hooks,
                            "Stop",
                            "finish",
                            {"answer": resp.content},
                            self.root,
                            auto_confirm=self.auto_confirm,
                            confirm_fn=self.confirm_fn,
                            trusted_hashes=self._trusted_hook_hashes,
                        )
                        if not stop_ok and step_idx < self.config.budget.max_steps:
                            st.messages.append(LLMMessage(
                                role="user",
                                content=f"Stop hook blocked completion:\n{self._truncate(stop_msg)}",
                            ))
                            st.steps.append(step)
                            continue
                    st.steps.append(step)
                    return resp.content, st

                loop_stop_msg: Optional[str] = None
                pending_tcs = list(resp.tool_calls)
                completed_tcs = 0

                def _record_tool_result(tc: ToolCall, result: ToolResult) -> None:
                    nonlocal first_task_cp, completed_tcs, loop_stop_msg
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
                    if result.output:
                        self._emit("tool_output", result.output[:1200])
                    self._emit("tool_result", self._format_tool_result(tc, result))

                    args_dict = tc.arguments if isinstance(tc.arguments, dict) else {}
                    args_key = json.dumps(args_dict, sort_keys=True, ensure_ascii=False, default=str)
                    sig = (tc.name, args_key, result.ok, result.output[:200])
                    recent_sigs.append(sig)
                    consecutive_repeats = 0
                    for prev in reversed(recent_sigs):
                        if prev == sig:
                            consecutive_repeats += 1
                        else:
                            break

                    if tc.name in _WRITE_TOOLS and result.ok:
                        window_calls.clear()
                        window_repeats = 0
                    else:
                        call_key = (tc.name, args_key)
                        window_calls.append(call_key)
                        if len(window_calls) > _LOOP_WINDOW_SIZE:
                            del window_calls[:-_LOOP_WINDOW_SIZE]
                        window_repeats = sum(1 for item in window_calls if item == call_key)

                    if tc.name in ("apply_patch", "replace_symbol", "write_file", "run_command"):
                        target_key = (
                            str(args_dict.get("command", ""))
                            if tc.name == "run_command"
                            else str(args_dict.get("path", ""))
                        )
                        f_key = (tc.name, target_key)
                        if not result.ok:
                            fail_streak_map[f_key] = fail_streak_map.get(f_key, 0) + 1
                        else:
                            fail_streak_map.pop(f_key, None)
                        fail_streak = fail_streak_map.get(f_key, 0)
                    else:
                        fail_streak = 0

                    max_repeats = max(consecutive_repeats, window_repeats)
                    tool_out = result.output
                    if max_repeats >= 3 or fail_streak >= 3:
                        loop_stop_msg = (
                            f"Остановлено: обнаружено зацикливание (инструмент {tc.name} "
                            "повторяется без прогресса)."
                        )
                    elif max_repeats == 2 or fail_streak == 2:
                        tool_out += DEFAULT_LOOP_HINT

                    st.messages.append(LLMMessage(
                        role="tool",
                        tool_call_id=tc.id,
                        name=tc.name,
                        content=tool_out,
                    ))
                    if result.images:
                        st.messages.append(LLMMessage(
                            role="user",
                            content="[Скриншот экрана из screen_capture]",
                            images=list(result.images),
                        ))
                    completed_tcs += 1

                idx_tc = 0
                while idx_tc < len(resp.tool_calls):
                    if cancel_event is not None and cancel_event.is_set():
                        raise TaskCancelled("Задача остановлена пользователем.")
                    tc = resp.tool_calls[idx_tc]
                    if self._is_parallel_read_tool(tc.name, tc.arguments):
                        batch_end = idx_tc + 1
                        while (
                            batch_end < len(resp.tool_calls)
                            and self._is_parallel_read_tool(resp.tool_calls[batch_end].name, resp.tool_calls[batch_end].arguments)
                        ):
                            batch_end += 1
                        batch = resp.tool_calls[idx_tc:batch_end]
                        for btc in batch:
                            self._emit("tool_call", self._format_tool_call(btc))
                        if len(batch) > 1 and (cancel_event is None or not cancel_event.is_set()):
                            pool = ThreadPoolExecutor(max_workers=min(6, len(batch)))
                            cancelled_batch = False
                            try:
                                futures = [
                                    (btc, pool.submit(self._safe_dispatch, btc, state=st, step_idx=step_idx))
                                    for btc in batch
                                ]
                                for btc, fut in futures:
                                    while not fut.done():
                                        if cancel_event is not None and cancel_event.is_set():
                                            cancelled_batch = True
                                            raise TaskCancelled("Задача остановлена пользователем.")
                                        try:
                                            fut.result(timeout=0.05)
                                        except FuturesTimeoutError:
                                            continue
                                        except Exception:
                                            break
                                    res = fut.result()
                                    _record_tool_result(btc, res)
                                    idx_tc += 1
                            except (TaskCancelled, KeyboardInterrupt):
                                cancelled_batch = True
                                raise
                            finally:
                                try:
                                    pool.shutdown(wait=not cancelled_batch, cancel_futures=cancelled_batch)
                                except TypeError:
                                    pool.shutdown(wait=not cancelled_batch)
                        else:
                            res = self._safe_dispatch(batch[0], state=st, step_idx=step_idx)
                            _record_tool_result(batch[0], res)
                            idx_tc += 1
                    else:
                        self._emit("tool_call", self._format_tool_call(tc))
                        skipped_by_user = False
                        eff_confirm_edits = self.confirm_edits if st.confirm_edits is None else bool(st.confirm_edits)
                        if (
                            eff_confirm_edits
                            and not task_allow_all_edits
                            and not self._is_plan_mode(st)
                            and tc.name in _WRITE_TOOLS
                            and self.edit_confirm_fn is not None
                        ):
                            need_ask, summary, diff_preview = self._preview_edit(tc, st)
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
                            if (
                                first_task_cp is not None
                                and not self._is_plan_mode(st)
                                and tc.name in _WRITE_TOOLS
                            ):
                                args_dict = tc.arguments if isinstance(tc.arguments, dict) else {}
                                for pkey in ("path", "to"):
                                    if args_dict.get(pkey):
                                        target_pre = resolve_inside(self.root, str(args_dict.get(pkey, "")))
                                        if target_pre is not None:
                                            SafetyManager.add_file_to_checkpoint(self.root, first_task_cp, target_pre)
                            result = self._safe_dispatch(tc, state=st, step_idx=step_idx)
                        _record_tool_result(tc, result)
                        idx_tc += 1

                last_step_escalate = any(
                    (not r.ok) or (r.name in _WRITE_TOOLS) or r.name == "run_command"
                    for r in step.tool_results
                )
                pending_tcs = []
                completed_tcs = 0
                st.steps.append(step)
                self._drain_steering(st)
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
            st.last_cached_tokens = st.total_cached_tokens - start_cached
            st.last_thinking_tokens = st.total_thinking_tokens - start_think
            st.last_cost_usd = st.total_cost_usd - start_cost
            st.last_model = last_model
            if self.close_lsp_on_finish:
                with self._lsp_lock:
                    self.lsp.close_all()
                self.bg_tasks.stop_all()
            if self.close_mcp_on_finish:
                self.mcp.close_all()