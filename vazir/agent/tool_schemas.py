"""Схемы инструментов (JSON Schema) и классификация прав доступа для AgentLoop."""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, List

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
            "description": "Propose a concise durable project note for .ai/NOTES.md; it is saved only if the user approves.",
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
            "name": "run_subagent",
            "description": (
                "Delegate a focused subtask to an isolated subagent with its own context window. "
                "Use role='explorer' (fast read-only codebase search), 'reviewer' (fresh-context diff review), "
                "'tester' (test failure diagnosis), 'coder' (isolated edits), or a custom agent profile name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "role": {"type": "string", "default": "explorer"},
                    "tier": {"type": "string", "enum": ["auto", "fast", "primary"]},
                    "max_steps": {"type": "integer", "default": 8},
                    "read_only": {"type": "boolean"},
                },
                "required": ["task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "enable_toolset",
            "description": (
                "Enable an additional toolset for this session when needed: "
                "'net_ops' (port_probe, listening_ports, download_file, ssh_exec), "
                "'system' (system_info, process_list/kill, service_control, background tasks, clipboard, open_target, notify), "
                "'desktop' (screen_capture, ui_tree, mouse_click, key_type)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["net_ops", "system", "desktop"],
                    }
                },
                "required": ["category"],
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
            "description": "Read a GitHub issue or pull request (gh CLI with REST API fallback, read-only).",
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
            "name": "gh_pr",
            "description": "Read full GitHub PR context: changed files, inline review comments, CI checks, and diff.",
            "parameters": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "repo": {"type": "string", "default": ""},
                    "include_diff": {"type": "boolean", "default": True},
                    "include_reviews": {"type": "boolean", "default": True},
                    "include_checks": {"type": "boolean", "default": True},
                },
                "required": ["number"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_run",
            "description": "Inspect GitHub Actions workflow runs and failed step logs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "integer"},
                    "branch": {"type": "string", "default": ""},
                    "failed_only": {"type": "boolean", "default": True},
                    "repo": {"type": "string", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_list",
            "description": "List open or closed issues/PRs in a GitHub repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["issue", "pr"], "default": "issue"},
                    "state": {"type": "string", "enum": ["open", "closed", "all"], "default": "open"},
                    "label": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "default": 15},
                    "repo": {"type": "string", "default": ""},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_search",
            "description": "Search issues, PRs, or code across GitHub.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "scope": {"type": "string", "enum": ["issues", "prs", "code"], "default": "issues"},
                    "repo": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "default": 10},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_blob",
            "description": "Read a file or directory listing from a remote GitHub repository without cloning.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "path": {"type": "string", "default": ""},
                    "ref": {"type": "string", "default": "HEAD"},
                },
                "required": ["repo"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_alerts",
            "description": "Read Dependabot or Code Scanning security alerts for a GitHub repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["dependabot", "code-scanning"], "default": "dependabot"},
                    "state": {"type": "string", "default": "open"},
                    "repo": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "default": 15},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_create_pr",
            "description": "Push current branch and create a GitHub Pull Request (draft by default; requires confirmation).",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "body": {"type": "string", "default": ""},
                    "base": {"type": "string", "default": ""},
                    "head": {"type": "string", "default": ""},
                    "draft": {"type": "boolean", "default": True},
                    "repo": {"type": "string", "default": ""},
                },
                "required": ["title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_comment",
            "description": "Post a comment on a GitHub issue or pull request (always requires confirmation).",
            "parameters": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "body": {"type": "string"},
                    "kind": {"type": "string", "enum": ["issue", "pr"], "default": "issue"},
                    "repo": {"type": "string", "default": ""},
                },
                "required": ["number", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "gh_post_review",
            "description": "Post a Pull Request review with optional inline comments (always requires confirmation).",
            "parameters": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "body": {"type": "string"},
                    "event": {"type": "string", "enum": ["COMMENT", "APPROVE", "REQUEST_CHANGES"], "default": "COMMENT"},
                    "comments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "line": {"type": "integer"},
                                "body": {"type": "string"},
                            },
                            "required": ["path", "line", "body"],
                        },
                    },
                    "repo": {"type": "string", "default": ""},
                },
                "required": ["number", "body"],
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

WRITE_TOOLS = frozenset({
    "write_file", "apply_patch", "replace_symbol", "move_file", "delete_file",
    "download_file", "clipboard_write", "start_background", "stop_task",
    "process_kill", "ssh_exec", "open_target", "mouse_click", "key_type",
    "gh_create_pr", "gh_comment", "gh_post_review",
})
HOST_READ_TOOLS = frozenset({"screen_capture", "ui_tree"})
FULL_CONTROL_TOOLS = frozenset({"process_kill", "mouse_click", "key_type"})
LSP_READ_TOOLS = frozenset({"get_symbols", "find_definition", "find_references", "check_file"})
PARALLEL_READ_TOOLS = frozenset({
    "read_file", "read_files", "get_skeleton", "grep", "find_files", "get_map",
    "git_status", "git_diff", "git_log", "system_info", "process_list",
    "listening_ports", "port_probe",
    "gh_issue", "gh_pr", "gh_run", "gh_list", "gh_search", "gh_blob", "gh_alerts",
})
READ_ONLY_TOOLS = PARALLEL_READ_TOOLS | LSP_READ_TOOLS

DEFERRED_TOOLSETS: Dict[str, FrozenSet[str]] = {
    "net_ops": frozenset({"port_probe", "listening_ports", "download_file", "ssh_exec"}),
    "system": frozenset({
        "system_info", "process_list", "process_kill", "service_control",
        "start_background", "task_output", "stop_task", "clipboard_read",
        "clipboard_write", "open_target", "desktop_notify",
    }),
    "desktop": frozenset({"screen_capture", "ui_tree", "mouse_click", "key_type"}),
}

TOOL_TO_TOOLSET: Dict[str, str] = {
    tool_name: cat
    for cat, names in DEFERRED_TOOLSETS.items()
    for tool_name in names
}
