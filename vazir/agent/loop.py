"""Главный автономный ReAct-цикл: LLM (stream) -> Tool Call -> Diff -> LSP -> Verification."""

from __future__ import annotations

import ast
import json
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from vazir.agent.router import LLMMessage, ModelRouter, TaskCancelled, ToolCall
from vazir.context.mapper import (
    GitDetector,
    collect_files,
    estimate_tokens,
    filter_entries,
    find_files,
    render_code_map,
    render_full_map,
)
from vazir.context.extensions import (
    ExtensionRegistry,
    extension_context_block,
    load_extensions_registry,
    run_hooks,
    skills_index_block,
)
from vazir.context.notes import add_note, notes_block, repo_rules_block
from vazir.context.skeleton import UniversalImportTracer, UniversalSkeletonExtractor
from vazir.core.config import (
    DEFAULT_CLI_SYSTEM_PROMPT,
    DEFAULT_LOOP_HINT,
    DEFAULT_PLAN_MODE_INSTRUCTIONS,
    DEFAULT_VERIFY_FAIL_PREFIX,
    PLAN_SAFE_COMMANDS,
    SHELL_META,
    HookRule,
    VazirConfig,
)
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_host_path, resolve_inside
from vazir.tools.desktop import key_type, mouse_click, screen_capture, ui_tree
from vazir.tools.fs import (
    compute_diff,
    delete_file,
    grep,
    move_file,
    patch_file,
    preview_patch,
    read_file,
    read_files,
    read_source,
    replace_symbol,
    write_file,
)
from vazir.tools.lsp import LSPManager
from vazir.tools.mcp import MCPManager
from vazir.tools.net import (
    download_file,
    gh_issue,
    http_request,
    listening_ports,
    port_probe,
    ssh_exec,
    web_fetch,
    web_search,
)
from vazir.tools.runner import ExecutionRunner
from vazir.tools.system import (
    BackgroundTaskManager,
    clipboard_read,
    clipboard_write,
    desktop_notify,
    open_target,
    process_kill,
    process_list,
    service_control,
    system_info,
)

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
    {
        "type": "function",
        "function": {
            "name": "read_files",
            "description": "Read multiple project files or line ranges in a single call to save steps.",
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "start_line": {"type": "integer"},
                                "end_line": {"type": "integer"},
                            },
                            "required": ["path"],
                        },
                    }
                },
                "required": ["files"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_symbol",
            "description": "Replace a Python function, async function, class, or Class.method by name using AST.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "symbol": {"type": "string"},
                    "replacement": {"type": "string"},
                },
                "required": ["path", "symbol", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_status",
            "description": "Return concise read-only git status (--short --branch).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_diff",
            "description": "Return read-only git diff (optional path and staged=true).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": ""},
                    "staged": {"type": "boolean", "default": False},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_log",
            "description": "Return read-only git commit history (--oneline --decorate).",
            "parameters": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "default": 10},
                    "path": {"type": "string", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_symbols",
            "description": "List classes, functions, and methods with line ranges in a file (LSP with Python AST fallback).",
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
            "name": "find_definition",
            "description": "Find symbol definition location via LSP (1-based line and column).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                    "column": {"type": "integer", "default": 1},
                },
                "required": ["path", "line"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_references",
            "description": "Find all references to a symbol via LSP (1-based line and column).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "line": {"type": "integer"},
                    "column": {"type": "integer", "default": 1},
                },
                "required": ["path", "line"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_file",
            "description": "Run LSP diagnostics on a file without editing it.",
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
            "name": "update_plan",
            "description": "Update the task checklist stored in session state to track progress across steps.",
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "done"],
                                },
                            },
                            "required": ["text", "status"],
                        },
                    }
                },
                "required": ["items"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": "Ask the user a concise clarifying question with optional choices before making risky assumptions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "Load full instructions and resource paths of an available skill by name.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Fetch a web page or JSON endpoint (HTML stripped to clean text, SSRF-protected).",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}, "max_chars": {"type": "integer", "default": 24000}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web using configured search backend (DuckDuckGo/SearXNG/Tavily/Brave).",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "http_request",
            "description": "Make an HTTP request (GET/POST/PUT/PATCH/DELETE) for API testing.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "default": "GET"},
                    "url": {"type": "string"},
                    "headers": {"type": "object"},
                    "json_body": {},
                    "body": {"type": "string"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "port_probe",
            "description": "Check DNS resolution, TCP port reachability, and optional TLS certificate info.",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string"},
                    "port": {"type": "integer"},
                    "check_tls": {"type": "boolean", "default": False},
                },
                "required": ["host", "port"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "listening_ports",
            "description": "List listening network ports and owning PIDs on this machine.",
            "parameters": {"type": "object", "properties": {"filter": {"type": "string", "default": ""}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "download_file",
            "description": "Download a file from URL strictly into the project with optional SHA-256 verification.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "path": {"type": "string"},
                    "sha256": {"type": "string", "default": ""},
                },
                "required": ["url", "path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_issue",
            "description": "Read a GitHub issue or pull request using the `gh` CLI (read-only).",
            "parameters": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "kind": {"type": "string", "enum": ["issue", "pr"], "default": "issue"},
                    "repo": {"type": "string", "default": ""},
                },
                "required": ["number"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ssh_exec",
            "description": "Run a shell command on an SSH host alias from ~/.ssh/config.",
            "parameters": {
                "type": "object",
                "properties": {"host": {"type": "string"}, "command": {"type": "string"}},
                "required": ["host", "command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_info",
            "description": "Inspect OS, CPU, RAM, disk, installed toolchains, and env var names (no values).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "process_list",
            "description": "List running OS processes (optional name filter).",
            "parameters": {"type": "object", "properties": {"filter": {"type": "string", "default": ""}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "process_kill",
            "description": "Terminate a process by PID (requires full-control access level).",
            "parameters": {
                "type": "object",
                "properties": {"pid": {"type": "integer"}},
                "required": ["pid"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "service_control",
            "description": "Check status or start/stop/restart an OS service.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "action": {"type": "string", "enum": ["status", "start", "stop", "restart"], "default": "status"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "start_background",
            "description": "Start a long-running background process (dev server, worker) and return task_id.",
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
            "name": "task_output",
            "description": "Read status and recent output lines of a background task.",
            "parameters": {
                "type": "object",
                "properties": {"task_id": {"type": "string"}, "tail": {"type": "integer", "default": 80}},
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stop_task",
            "description": "Stop a running background task by task_id.",
            "parameters": {
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clipboard_read",
            "description": "Read current text from the OS clipboard.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clipboard_write",
            "description": "Write text to the OS clipboard.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_target",
            "description": "Open a file, folder, or URL in the default OS application.",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_notify",
            "description": "Show a native OS notification.",
            "parameters": {
                "type": "object",
                "properties": {"title": {"type": "string"}, "message": {"type": "string"}},
                "required": ["title", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screen_capture",
            "description": "Capture a screenshot (requires host-read or full-control access).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "default": ""}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ui_tree",
            "description": "Inspect accessible UI elements of desktop windows (requires host-read/full-control).",
            "parameters": {
                "type": "object",
                "properties": {"window_title": {"type": "string", "default": ""}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mouse_click",
            "description": "Click at screen coordinates (x, y) (requires full-control + fail-safe).",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
                    "double": {"type": "boolean", "default": False},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "key_type",
            "description": "Type text or press hotkey combination (requires full-control + fail-safe).",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "default": ""},
                    "hotkey": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
]

_WRITE_TOOLS = frozenset({
    "write_file", "apply_patch", "replace_symbol", "move_file", "delete_file",
    "download_file", "clipboard_write", "start_background", "stop_task",
    "process_kill", "ssh_exec", "open_target", "mouse_click", "key_type",
})
_HOST_READ_TOOLS = frozenset({"screen_capture", "ui_tree"})
_FULL_CONTROL_TOOLS = frozenset({"process_kill", "mouse_click", "key_type"})
_LSP_READ_TOOLS = frozenset({"get_symbols", "find_definition", "find_references", "check_file"})
_PARALLEL_READ_TOOLS = frozenset({
    "read_file", "read_files", "get_skeleton", "grep", "find_files", "get_map",
    "git_status", "git_diff", "git_log", "system_info", "process_list",
    "listening_ports", "port_probe",
})
_READ_ONLY_TOOLS = _PARALLEL_READ_TOOLS | _LSP_READ_TOOLS
_PLAN_SAFE_COMMANDS = PLAN_SAFE_COMMANDS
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
    plan_mode: bool = False
    plan_items: List[Dict[str, str]] = field(default_factory=list)
    untrusted_external: bool = False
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
        self._active_cancel_event: Optional[threading.Event] = None
        self._state_lock = threading.Lock()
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

    def _is_parallel_read_tool(self, tool_name: str) -> bool:
        if tool_name in _PARALLEL_READ_TOOLS:
            return True
        return self.mcp.has_tool(tool_name) and self.mcp.is_read_only_tool(tool_name)

    def _active_tool_schemas(self, state: Optional[AgentState] = None) -> List[Dict[str, Any]]:
        plan_mode = self._is_plan_mode(state)
        schemas: List[Dict[str, Any]] = []
        for schema in TOOL_SCHEMAS:
            fn_name = (schema.get("function") or {}).get("name")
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

    def _build_system_prompt(self, state: Optional[AgentState] = None) -> str:
        parts: List[str] = [
            SYSTEM_PROMPT,
            f"[ENVIRONMENT]\nOS: {sys.platform} | Python: {sys.executable}",
        ]
        mode = (state.prompt_mode if state and state.prompt_mode else self.config.prompts.active_prompt).lower()
        custom = self.config.prompts.custom_prompt.strip()
        if mode == "custom" and custom:
            parts.append(f"[USER INSTRUCTIONS]\n{custom}")
        repo_rules = repo_rules_block(self.root).strip()
        if repo_rules:
            parts.append(repo_rules)
        ext_ctx = extension_context_block(self.extensions).strip()
        if ext_ctx:
            parts.append(ext_ctx)
        skills_idx = skills_index_block(self.extensions).strip()
        if skills_idx:
            parts.append(skills_idx)
        if self.config.project.notes_enabled:
            notes = notes_block(self.root).strip()
            if notes:
                parts.append(notes)
        if self.access_level != "repo":
            parts.append(f"[ACCESS LEVEL: {self.access_level}]")
        if self._is_plan_mode(state):
            parts.append(DEFAULT_PLAN_MODE_INSTRUCTIONS)
        return "\n\n".join(parts)

    def refresh_system_prompt(self, state: AgentState) -> None:
        """Обновляет system-сообщение в состоянии после смены режима промпта."""
        prompt_text = self._build_system_prompt(state)
        if state.messages and state.messages[0].role == "system":
            if state.messages[0].content != prompt_text:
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
            head = tree_map[:3500]
            if "\n" in head:
                head = head.rsplit("\n", 1)[0]
            tree_map = head + "\n... (карта сокращена)"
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

    @staticmethod
    def _find_python_symbol_span(source: str, symbol: str) -> Optional[Tuple[int, int]]:
        """Находит диапазон строк (1-based, inclusive) для top-level символа или Class.method."""
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return None

        parts = [p for p in symbol.split(".") if p]
        if not parts:
            return None

        nodes = tree.body
        target_node: Optional[ast.AST] = None
        if len(parts) == 1:
            for node in nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == parts[0]:
                    target_node = node
                    break
        elif len(parts) == 2:
            cls_name, method_name = parts
            for node in nodes:
                if isinstance(node, ast.ClassDef) and node.name == cls_name:
                    for sub in node.body:
                        if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == method_name:
                            target_node = sub
                            break
                    break

        if target_node is None:
            return None
        end_ln = getattr(target_node, "end_lineno", None)
        start_ln = getattr(target_node, "lineno", None)
        if start_ln is None or end_ln is None:
            return None
        decors = getattr(target_node, "decorator_list", None) or []
        if decors:
            start_ln = min([start_ln] + [getattr(d, "lineno", start_ln) for d in decors])
        return (start_ln, end_ln)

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

    def _preview_edit(self, tc: ToolCall) -> Tuple[bool, str, str]:
        """Возвращает (нужно_ли_подтверждение, заголовок, diff) перед изменением файла."""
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
        total = 0
        for m in messages:
            total += estimate_tokens(m.content) + 4
            for tc in m.tool_calls:
                total += estimate_tokens(tc.name) + estimate_tokens(str(tc.arguments))
        return total

    @staticmethod
    def _tools_tokens(tools: Optional[List[Dict[str, Any]]]) -> int:
        if not tools:
            return 0
        return estimate_tokens(json.dumps(tools, ensure_ascii=False))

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

    @staticmethod
    def _sanitize_tool_pairs(messages: List[LLMMessage]) -> None:
        """Удаляет осиротевшие role='tool' сообщения, потерявшие свой assistant(tool_calls)."""
        cleaned: List[LLMMessage] = []
        active_tool_ids: Optional[set[str]] = None
        for m in messages:
            if m.role == "assistant":
                cleaned.append(m)
                active_tool_ids = {tc.id for tc in m.tool_calls} if m.tool_calls else None
            elif m.role == "tool":
                if active_tool_ids is not None and (not m.tool_call_id or m.tool_call_id in active_tool_ids):
                    cleaned.append(m)
            else:
                cleaned.append(m)
                active_tool_ids = None
        if len(cleaned) != len(messages):
            messages[:] = cleaned

    def _effective_context_budget(self) -> int:
        global_budget = self.config.budget.max_context_tokens
        model_win = self.router.active_context_window()
        if model_win is not None and model_win > 0:
            return min(global_budget, model_win) if global_budget > 0 else model_win
        return global_budget

    def compact_history(self, state: AgentState) -> Tuple[bool, str]:
        """Ручное сжатие истории сессии (/compact) через fast-модель или усечение tool-выводов."""
        msgs = state.messages
        if len(msgs) <= 3:
            return True, "История и так компактна — сжимать нечего."
        before_tok = self._messages_tokens(msgs)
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
                chunks = self._format_chunk_for_summary(to_summarize)
                if chunks and self.router.fast_models():
                    summary = self.router.summarize_history("\n".join(chunks))
                    if summary:
                        note = LLMMessage(role="user", content=f"[Сводка ранних шагов (/compact)]\n{summary}")
                        del msgs[1:cut_end]
                        self._sanitize_tool_pairs(msgs)
                        msgs.insert(1, note)
                        summary_used = True
        after_tok = self._messages_tokens(msgs)
        with self._state_lock:
            state.read_cache.clear()
        mode = "суммаризация fast-моделью" if summary_used else f"усечено tool-выводов: {compacted_tools}"
        return True, f"Контекст сжат ({mode}): ~{before_tok} -> ~{after_tok} токенов."

    def _trim_history(
        self,
        messages: List[LLMMessage],
        state: Optional[AgentState] = None,
        *,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Сжимает старые tool-выводы и ходы с сохранением исходной задачи и целостности tool_calls."""
        raw_budget = self._effective_context_budget()
        if raw_budget <= 0:
            return

        tool_tokens = self._tools_tokens(tools)
        budget = raw_budget
        if tool_tokens > 0 and raw_budget > tool_tokens + 512:
            budget = raw_budget - tool_tokens
        if raw_budget > tool_tokens + 2048:
            budget -= min(1024, budget // 8)

        if self._messages_tokens(messages) <= budget:
            return

        trimmed = False
        keep_tail = 4
        cutoff = max(1, len(messages) - keep_tail)
        for idx in range(1, cutoff):
            if messages[idx].role == "tool" and len(messages[idx].content) > 200:
                messages[idx].content = "[previous tool output omitted to fit context budget]"
                trimmed = True
                if self._messages_tokens(messages) <= budget:
                    if state is not None:
                        with self._state_lock:
                            state.read_cache.clear()
                    return

        removed_chunks: List[str] = []
        while len(messages) > 3 and self._messages_tokens(messages) > budget:
            genuine_user_indices = [
                i for i, m in enumerate(messages[1:], 1)
                if m.role == "user" and not m.content.startswith(_VERIFY_FAIL_PREFIX)
            ]
            if len(genuine_user_indices) >= 2:
                chunk = messages[genuine_user_indices[0]:genuine_user_indices[1]]
                removed_chunks.extend(self._format_chunk_for_summary(chunk))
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
            removed_chunks.extend(self._format_chunk_for_summary(chunk))
            del messages[step_start:step_end]
            trimmed = True

        # Аварийный проход для сверхдлинных ответов инструментов в оставшемся хвосте
        if self._messages_tokens(messages) > budget:
            for idx in range(1, len(messages)):
                if messages[idx].role == "tool" and len(messages[idx].content) > 400:
                    messages[idx].content = messages[idx].content[:350] + "\n... [truncated to fit context budget]"
                    trimmed = True
                    if self._messages_tokens(messages) <= budget:
                        break

        self._sanitize_tool_pairs(messages)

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

        if trimmed and state is not None:
            with self._state_lock:
                state.read_cache.clear()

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
        """Исполняет один инструмент, строит diff и при изменении файла запускает LSP."""
        args = call.arguments if isinstance(call.arguments, dict) else {}
        name = call.name
        modified: Optional[str] = None
        diff_text = ""
        images: List[Dict[str, str]] = []
        max_cp = self.config.project.max_checkpoints
        eff_auto_confirm = self.auto_confirm and not (state is not None and state.untrusted_external)

        if self._is_plan_mode(state) and name in _WRITE_TOOLS:
            return ToolResult(
                name=name,
                ok=False,
                output="Режим /plan (read-only): изменение файлов отключено. Выключите /plan off для правок.",
            )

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
            if state is not None and sig is not None:
                with self._state_lock:
                    cached_entry = state.read_cache.get(cache_key, (0, -1, -1))
                if cached_entry[1:] == sig:
                    return ToolResult(
                        name=name,
                        ok=True,
                        output=f"[Файл {norm} (lines {start_line}-{end_line or 'EOF'}) не менялся со шага {cached_entry[0]}]",
                    )
            if target is None and self.access_level != "repo":
                host_p = resolve_host_path(self.root, rel, access_level=self.access_level)
                if host_p is not None and host_p.is_file():
                    try:
                        h_lines = read_source(host_p).split("\n")
                        h_total = len(h_lines)
                        s_ln = max(1, start_line)
                        e_ln = h_total if end_line is None else min(h_total, end_line)
                        if end_line is None and (e_ln - s_ln + 1) > 400:
                            e_ln = s_ln + 399
                        w = len(str(e_ln))
                        numbered = [f"{i:>{w}} | {h_lines[i - 1]}" for i in range(s_ln, e_ln + 1)]
                        ok, out = True, "\n".join([f"# {host_p} (lines {s_ln}-{e_ln} of {h_total})", *numbered])
                    except (OSError, ValueError) as exc:
                        ok, out = False, f"Не удалось прочитать {rel}: {exc}"
                else:
                    ok, out = False, f"Заблокировано или файл не найден (access={self.access_level}): {rel}"
            else:
                ok, out = read_file(self.root, rel, start_line, end_line, max_lines=400)
                if ok and state is not None and sig is not None:
                    with self._state_lock:
                        state.read_cache[cache_key] = (step_idx, sig[0], sig[1])
                        state.file_read_versions[norm] = sig
        elif name == "read_files":
            raw_files = args.get("files")
            if not isinstance(raw_files, list):
                ok, out = False, "Ожидается массив files."
            else:
                ok, out = read_files(self.root, raw_files, max_lines_each=400)
                if ok and state is not None:
                    with self._state_lock:
                        for entry in raw_files[:20]:
                            if isinstance(entry, dict) and entry.get("path"):
                                p_rel = str(entry["path"])
                                t = resolve_inside(self.root, p_rel)
                                if t is not None and t.is_file():
                                    s = self._file_sig(t)
                                    if s is not None:
                                        state.file_read_versions[self._norm_rel(p_rel)] = s
        elif name == "replace_symbol":
            rel = str(args.get("path", ""))
            symbol = str(args.get("symbol", ""))
            replacement = str(args.get("replacement", ""))
            norm = self._norm_rel(rel)
            target = resolve_inside(self.root, rel)
            if state is not None and target is not None:
                with self._state_lock:
                    known_sig = state.file_read_versions.get(norm)
                if known_sig is not None:
                    cur_sig = self._file_sig(target)
                    if cur_sig is not None and cur_sig != known_sig:
                        return ToolResult(
                            name=name,
                            ok=False,
                            output=(
                                f"Файл {norm} изменился после последнего чтения — "
                                "перечитайте его через read_file перед replace_symbol."
                            ),
                        )
            old_text = self._snapshot_text(rel)
            ok, out = replace_symbol(self.root, rel, symbol, replacement, max_checkpoints=max_cp)
            if ok:
                modified = norm
                if old_text is not None:
                    new_text = self._snapshot_text(rel) or ""
                    diff_text = compute_diff(old_text, new_text, modified)
                self._invalidate_file_cache(state, modified)
                if state is not None and target is not None:
                    sig = self._file_sig(target)
                    if sig is not None:
                        with self._state_lock:
                            state.file_read_versions[modified] = sig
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
            if state is not None and target is not None:
                with self._state_lock:
                    known_sig = state.file_read_versions.get(norm)
                if known_sig is not None:
                    cur_sig = self._file_sig(target)
                    if cur_sig is not None and cur_sig != known_sig:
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
                diff_text = compute_diff(old_text, content.replace("\r\n", "\n"), modified)
                self._invalidate_file_cache(state, modified)
                if state is not None and target is not None:
                    sig = self._file_sig(target)
                    if sig is not None:
                        with self._state_lock:
                            state.file_read_versions[modified] = sig
        elif name == "apply_patch":
            rel = str(args.get("path", ""))
            norm = self._norm_rel(rel)
            target = resolve_inside(self.root, rel)
            known_sig: Optional[Tuple[int, int]] = None
            if state is not None:
                with self._state_lock:
                    known_sig = state.file_read_versions.get(norm)
            if target is not None and known_sig is not None:
                cur_sig = self._file_sig(target)
                if cur_sig is not None and cur_sig != known_sig:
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
                        with self._state_lock:
                            state.file_read_versions[modified] = sig
            elif state is not None and known_sig is None:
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
                ignore_files=self.config.project.ignore_files,
            )
        elif name == "git_status":
            ok, out = GitDetector.get_status_summary(self.root)
        elif name == "git_diff":
            ok, out = GitDetector.get_diff(
                self.root,
                path=str(args.get("path", "") or ""),
                staged=bool(args.get("staged", False)),
            )
        elif name == "git_log":
            try:
                cnt = int(args.get("count", 10))
            except (TypeError, ValueError):
                cnt = 10
            ok, out = GitDetector.get_log(self.root, count=cnt, path=str(args.get("path", "") or ""))
        elif name == "get_symbols":
            with self._lsp_lock:
                ok, out = self.lsp.get_symbols(str(args.get("path", "")))
        elif name == "find_definition":
            try:
                ln = int(args.get("line", 1))
                col = int(args.get("column", 1))
            except (TypeError, ValueError):
                ok, out = False, "Некорректные аргументы line/column."
            else:
                with self._lsp_lock:
                    ok, out = self.lsp.find_definition(str(args.get("path", "")), ln, col)
        elif name == "find_references":
            try:
                ln = int(args.get("line", 1))
                col = int(args.get("column", 1))
            except (TypeError, ValueError):
                ok, out = False, "Некорректные аргументы line/column."
            else:
                with self._lsp_lock:
                    ok, out = self.lsp.find_references(str(args.get("path", "")), ln, col)
        elif name == "check_file":
            with self._lsp_lock:
                lsp_ok, diags, status = self.lsp.check_file(str(args.get("path", "")))
            if diags:
                diag_text = "\n".join(d.format() for d in diags[:30])
                out = f"{status}\n{diag_text}"
            else:
                out = status
            ok = lsp_ok
        elif name == "update_plan":
            raw_items = args.get("items")
            if not isinstance(raw_items, list):
                ok, out = False, "Ожидается массив items."
            else:
                cleaned: List[Dict[str, str]] = []
                for it in raw_items[:30]:
                    if isinstance(it, dict) and str(it.get("text", "")).strip():
                        st_val = str(it.get("status", "pending")).lower()
                        if st_val not in ("pending", "in_progress", "done"):
                            st_val = "pending"
                        cleaned.append({"text": str(it["text"]).strip(), "status": st_val})
                had_plan = bool(state is not None and state.plan_items)
                if state is not None:
                    state.plan_items = cleaned
                formatted = self._format_plan_items(cleaned) or "(план пуст)"
                done_count = sum(1 for it in cleaned if it.get("status") == "done")
                total_count = len(cleaned)
                all_done = total_count > 0 and done_count == total_count
                if not had_plan or all_done or total_count == 0:
                    self._emit("plan", formatted)
                else:
                    active = next((it for it in cleaned if it.get("status") == "in_progress"), None)
                    if active is None:
                        active = next((it for it in cleaned if it.get("status") == "pending"), cleaned[-1])
                    icons = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]"}
                    icon = icons.get(active.get("status", "pending"), "[ ]")
                    self._emit("plan", f"✓ План {done_count}/{total_count}: {icon} {active.get('text', '')}")
                ok, out = True, f"План обновлён ({len(cleaned)} шагов):\n{formatted}"
        elif name == "ask_user":
            question = str(args.get("question", "")).strip()
            raw_opts = args.get("options") or []
            options = [str(o) for o in raw_opts if str(o).strip()] if isinstance(raw_opts, list) else []
            if not question:
                ok, out = False, "Пустой вопрос."
            elif self.ask_fn is None:
                ok, out = False, "Интерактивный ввод ask_user недоступен в этом режиме."
            else:
                answer = self.ask_fn(question, options)
                ok, out = True, answer or "(пользователь оставил ответ пустым)"
        elif name == "run_command":
            cmd_str = str(args.get("command", "")).strip()
            if self._is_plan_mode(state):
                allowed_plan = not SHELL_META.search(cmd_str) and any(
                    cmd_str == p or cmd_str.startswith(p + " ") for p in _PLAN_SAFE_COMMANDS
                )
                if not allowed_plan:
                    return ToolResult(
                        name=name,
                        ok=False,
                        output=f"Режим /plan (read-only): команда '{cmd_str}' недоступна.",
                    )
            ok, out = ExecutionRunner.run_streaming(
                cmd_str,
                self.root,
                on_line=lambda line: self._emit("cmd_line", line),
                timeout=self.config.project.command_timeout,
                extra_prefixes=self.config.project.safe_command_prefixes,
                denied_patterns=self.config.project.denied_command_patterns,
                auto_confirm=eff_auto_confirm,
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
        elif name == "load_skill":
            req = str(args.get("name", "")).strip()
            skill = self.extensions.skills.get(req)
            if skill is None:
                low = req.lower()
                skill = next((s for k, s in self.extensions.skills.items() if k.lower() == low), None)
            if skill is None:
                avail_names = ", ".join(sorted(self.extensions.skills)) or "(нет установленных навыков)"
                ok, out = False, f"Навык '{req}' не найден. Доступные: {avail_names}"
            else:
                ok, out = True, skill.load_body()
        elif name == "web_fetch":
            ok, out = web_fetch(
                str(args.get("url", "")),
                allow_local_net=self.config.project.allow_local_net,
                max_chars=int(args.get("max_chars", 24000) or 24000),
            )
            if ok and state is not None:
                with self._state_lock:
                    state.untrusted_external = True
                self._emit("taint", "1")
        elif name == "web_search":
            ok, out = web_search(
                str(args.get("query", "")),
                provider=self.config.project.search_provider,
                limit=int(args.get("limit", 5) or 5),
                search_url=self.config.project.search_url,
            )
            if ok and state is not None:
                with self._state_lock:
                    state.untrusted_external = True
                self._emit("taint", "1")
        elif name == "http_request":
            ok, out, is_ext = http_request(
                str(args.get("method", "GET")),
                str(args.get("url", "")),
                headers=args.get("headers") if isinstance(args.get("headers"), dict) else None,
                json_body=args.get("json_body"),
                body=str(args["body"]) if args.get("body") is not None else None,
                allow_local_net=True,
                auto_confirm=eff_auto_confirm,
                confirm_fn=self.confirm_fn,
            )
            if ok and is_ext and state is not None:
                with self._state_lock:
                    state.untrusted_external = True
                self._emit("taint", "1")
        elif name == "port_probe":
            try:
                p_num = int(args.get("port", 0))
            except (TypeError, ValueError):
                ok, out = False, "Некорректный номер порта."
            else:
                ok, out = port_probe(str(args.get("host", "")), p_num, check_tls=bool(args.get("check_tls", False)))
        elif name == "listening_ports":
            ok, out = listening_ports(str(args.get("filter", "") or ""))
        elif name == "download_file":
            ok, out = download_file(
                str(args.get("url", "")),
                str(args.get("path", "")),
                self.root,
                expected_sha256=str(args.get("sha256", "") or ""),
                allow_local_net=self.config.project.allow_local_net,
                auto_confirm=eff_auto_confirm,
                confirm_fn=self.confirm_fn,
            )
        elif name == "gh_issue":
            try:
                num = int(args.get("number", 0))
            except (TypeError, ValueError):
                ok, out = False, "Некорректный номер issue/PR."
            else:
                ok, out = gh_issue(
                    num,
                    kind=str(args.get("kind", "issue") or "issue"),
                    repo=str(args.get("repo", "") or ""),
                    root=self.root,
                )
                if ok and state is not None:
                    with self._state_lock:
                        state.untrusted_external = True
                    self._emit("taint", "1")
        elif name == "ssh_exec":
            ok, out = ssh_exec(
                str(args.get("host", "")),
                str(args.get("command", "")),
                self.root,
                denied_patterns=self.config.project.denied_command_patterns,
                auto_confirm=eff_auto_confirm,
                confirm_fn=self.confirm_fn,
                access_level=self.access_level,
            )
        elif name == "system_info":
            ok, out = system_info(self.root)
        elif name == "process_list":
            ok, out = process_list(str(args.get("filter", "") or ""))
        elif name == "process_kill":
            try:
                pid = int(args.get("pid", -1))
            except (TypeError, ValueError):
                ok, out = False, "Некорректный PID."
            else:
                ok, out = process_kill(
                    pid,
                    self.root,
                    access_level=self.access_level,
                    auto_confirm=eff_auto_confirm,
                    confirm_fn=self.confirm_fn,
                )
        elif name == "service_control":
            svc_action = str(args.get("action", "status") or "status")
            if self._is_plan_mode(state) and svc_action.strip().lower() != "status":
                ok, out = False, "Режим /plan (read-only): изменение состояния служб отключено."
            else:
                ok, out = service_control(
                    str(args.get("name", "")),
                    svc_action,
                    self.root,
                    access_level=self.access_level,
                    auto_confirm=eff_auto_confirm,
                    confirm_fn=self.confirm_fn,
                )
        elif name == "start_background":
            ok, out = self.bg_tasks.start_background(
                str(args.get("command", "")),
                self.root,
                extra_prefixes=self.config.project.safe_command_prefixes,
                denied_patterns=self.config.project.denied_command_patterns,
                auto_confirm=eff_auto_confirm,
                confirm_fn=self.confirm_fn,
                access_level=self.access_level,
            )
        elif name == "task_output":
            try:
                tail = int(args.get("tail", 80) or 80)
            except (TypeError, ValueError):
                tail = 80
            ok, out = self.bg_tasks.task_output(str(args.get("task_id", "")), tail=tail)
        elif name == "stop_task":
            ok, out = self.bg_tasks.stop_task(
                str(args.get("task_id", "")),
                self.root,
                access_level=self.access_level,
            )
        elif name == "clipboard_read":
            ok, out = clipboard_read()
        elif name == "clipboard_write":
            ok, out = clipboard_write(str(args.get("text", "")))
        elif name == "open_target":
            ok, out = open_target(
                str(args.get("target", "")),
                self.root,
                access_level=self.access_level,
                auto_confirm=eff_auto_confirm,
                confirm_fn=self.confirm_fn,
            )
        elif name == "desktop_notify":
            ok, out = desktop_notify(str(args.get("title", "vazir")), str(args.get("message", "")))
        elif name == "screen_capture":
            ok, out, b64 = screen_capture(
                self.root,
                save_path=str(args.get("path", "") or ""),
                access_level=self.access_level,
            )
            if ok and b64:
                images.append({"mime_type": "image/png", "data": b64})
        elif name == "ui_tree":
            ok, out = ui_tree(
                str(args.get("window_title", "") or ""),
                access_level=self.access_level,
            )
        elif name == "mouse_click":
            try:
                mx, my = int(args.get("x", 0)), int(args.get("y", 0))
            except (TypeError, ValueError):
                ok, out = False, "Некорректные координаты x/y."
            else:
                ok, out = mouse_click(
                    mx,
                    my,
                    self.root,
                    button=str(args.get("button", "left") or "left"),
                    double=bool(args.get("double", False)),
                    access_level=self.access_level,
                    auto_confirm=eff_auto_confirm,
                    confirm_fn=self.confirm_fn,
                )
        elif name == "key_type":
            hk = args.get("hotkey")
            ok, out = key_type(
                str(args.get("text", "") or ""),
                self.root,
                hotkey=[str(k) for k in hk] if isinstance(hk, list) else None,
                access_level=self.access_level,
                auto_confirm=eff_auto_confirm,
                confirm_fn=self.confirm_fn,
            )
        elif self.mcp.has_tool(name):
            if self._is_plan_mode(state) and not self.mcp.is_read_only_tool(name):
                ok, out = False, "Режим /plan (read-only): изменяющий MCP-инструмент отключён."
            else:
                ok, out = self.mcp.call_tool(
                    name,
                    args,
                    auto_confirm=eff_auto_confirm,
                    confirm_fn=self.confirm_fn,
                )
        else:
            ok, out = False, f"Неизвестный инструмент: {name}"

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
        pending_tcs: List[ToolCall] = []
        completed_tcs = 0
        warned_budget = False
        self._active_cancel_event = cancel_event

        try:
            for step_idx in range(1, self.config.budget.max_steps + 1):
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelled("Задача остановлена пользователем.")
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

                # Подставляем актуальный чеклист перед вызовом модели, не мутируя messages[0] (Prompt Cache).
                req_messages = list(st.messages)
                if st.plan_items:
                    req_messages.append(LLMMessage(
                        role="user",
                        content="[CURRENT PLAN]\n" + self._format_plan_items(st.plan_items),
                    ))

                self._emit("thinking_start", "")
                try:
                    resp = self.router.chat_stream(
                        req_messages,
                        tools=active_tools,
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

                # Скриншот уже передан и просмотрен моделью — очищаем base64, чтобы не слать его повторно.
                for prev_msg in st.messages:
                    if prev_msg.images:
                        prev_msg.images = []
                        prev_msg.content = f"[Скриншот экрана просмотрен на шаге {step_idx}]"

                task_steps += 1
                last_model = resp.model or resp.model_name
                st.total_cost_usd += resp.cost_usd
                st.total_input_tokens += resp.input_tokens
                st.total_output_tokens += resp.output_tokens
                st.total_cached_tokens += resp.cached_tokens
                think_tok = resp.thinking_tokens or (estimate_tokens(resp.thinking) if resp.thinking else 0)
                st.total_thinking_tokens += think_tok
                m_key = resp.model_name or resp.model or "unknown"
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
                    if self._is_parallel_read_tool(tc.name):
                        batch_end = idx_tc + 1
                        while (
                            batch_end < len(resp.tool_calls)
                            and self._is_parallel_read_tool(resp.tool_calls[batch_end].name)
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
                        if (
                            self.confirm_edits
                            and not task_allow_all_edits
                            and not self._is_plan_mode(st)
                            and tc.name in _WRITE_TOOLS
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