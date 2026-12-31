"""Zero-dependency MCP-клиент (stdio и Streamable HTTP) совместимый с .mcp.json / mcpServers."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from vazir import __version__
from vazir.core.config import (
    MCPServerConfig,
    _load_toml,
    parse_mcp_servers_dict,
    save_mcp_config,
    user_config_dir,
)

_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_SAFE_HOST_ENV_KEYS = (
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "COMSPEC", "WINDIR",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "PATHEXT",
    "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
)


def expand_env_vars(value: str) -> str:
    """Подставляет ${VAR} и ${VAR:-default} из переменных окружения."""
    def _repl(match: re.Match[str]) -> str:
        var_name = match.group(1)
        default = match.group(2) if match.group(2) is not None else ""
        return os.environ.get(var_name, default)

    return _ENV_REF_RE.sub(_repl, value)


def build_safe_mcp_env(extra_env: Dict[str, str]) -> Dict[str, str]:
    """Собирает чистое окружение для stdio MCP-сервера, не сливая API-ключи хоста."""
    env: Dict[str, str] = {}
    for k in _SAFE_HOST_ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    for k, v in extra_env.items():
        env[k] = expand_env_vars(v)
    return env


def _format_mcp_tool_result(result: Any) -> Tuple[bool, str]:
    if not isinstance(result, dict):
        return True, str(result)
    is_error = bool(result.get("isError", False))
    blocks = result.get("content")
    parts: List[str] = []
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(str(block.get("text", "")))
            elif btype == "resource":
                res = block.get("resource") or {}
                uri = res.get("uri", "")
                txt = res.get("text") or ""
                parts.append(f"[{uri}]\n{txt}" if txt else f"[resource: {uri}]")
            elif btype == "image":
                parts.append(f"[image: {block.get('mimeType', 'image/*')}]")
            else:
                parts.append(json.dumps(block, ensure_ascii=False))
    elif "structuredContent" in result:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=2))
    text = "\n".join(p for p in parts if p).strip() or json.dumps(result, ensure_ascii=False)
    return (not is_error), text


class MCPStdioClient:
    """JSON-RPC 2.0 клиент к MCP-серверу поверх stdio (newline-delimited JSON)."""

    def __init__(self, cfg: MCPServerConfig, root: Path) -> None:
        self.cfg = cfg
        self.root = root.resolve()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._inbox: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._reader: Optional[threading.Thread] = None
        self._next_id = 1
        self._initialized = False

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.is_alive() and self._initialized:
            return
        if not self.cfg.command:
            raise OSError(f"MCP-сервер '{self.cfg.name}': не указан command")
        self._inbox = queue.Queue()
        cmd = [expand_env_vars(self.cfg.command), *(expand_env_vars(a) for a in self.cfg.args)]
        env = build_safe_mcp_env(self.cfg.env)
        self._proc = subprocess.Popen(
            cmd,
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()
        try:
            resp = self._request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vazir", "version": __version__},
            })
            if resp is None:
                raise OSError(f"MCP-сервер '{self.cfg.name}' не ответил на initialize")
            self._notify("notifications/initialized", {})
            self._initialized = True
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        self._initialized = False
        if self._proc is None:
            return
        proc = self._proc
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=1)
            except OSError:
                pass
        self._proc = None

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._inbox.put(None)
            return
        try:
            while True:
                raw_line = proc.stdout.readline()
                if not raw_line:
                    self._inbox.put(None)
                    return
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text or not text.startswith("{"):
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._inbox.put(msg)
        except OSError:
            self._inbox.put(None)

    def _send(self, payload: Dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise OSError(f"MCP-сервер '{self.cfg.name}' не запущен")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: Any) -> Optional[Dict[str, Any]]:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + max(1.0, float(self.cfg.timeout))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                msg = self._inbox.get(timeout=remaining)
            except queue.Empty:
                return None
            if msg is None:
                return None
            if msg.get("id") == req_id and "method" not in msg:
                return msg

    def list_tools(self) -> List[Dict[str, Any]]:
        self.start()
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(20):
            params: Dict[str, Any] = {"cursor": cursor} if cursor else {}
            resp = self._request("tools/list", params)
            if not isinstance(resp, dict):
                break
            if "error" in resp:
                raise OSError(str(resp["error"]))
            result = resp.get("result") or {}
            items = result.get("tools") or []
            if isinstance(items, list):
                tools.extend(t for t in items if isinstance(t, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Tuple[bool, str]:
        self.start()
        resp = self._request("tools/call", {"name": name, "arguments": arguments})
        if resp is None:
            return False, f"Тайм-аут вызова MCP '{self.cfg.name}.{name}'"
        if "error" in resp:
            return False, f"Ошибка MCP '{self.cfg.name}.{name}': {resp['error']}"
        return _format_mcp_tool_result(resp.get("result"))


class MCPHttpClient:
    """Streamable HTTP / JSON-RPC клиент к удалённому или локальному MCP-серверу."""

    def __init__(self, cfg: MCPServerConfig) -> None:
        self.cfg = cfg
        self._next_id = 1
        self._session_id: Optional[str] = None
        self._initialized = False

    def stop(self) -> None:
        self._initialized = False
        self._session_id = None

    def _post(self, payload: Dict[str, Any], *, expect_response: bool = True) -> Optional[Dict[str, Any]]:
        if not self.cfg.url:
            raise OSError(f"MCP-сервер '{self.cfg.name}': не указан url")
        parsed = urllib.parse.urlparse(self.cfg.url)
        if parsed.scheme not in ("http", "https"):
            raise OSError(f"Неподдерживаемая схема URL для MCP: {self.cfg.url}")

        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        for k, v in self.cfg.headers.items():
            headers[k] = expand_env_vars(v)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        req = urllib.request.Request(
            self.cfg.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._session_id = sid
            if not expect_response:
                return None
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read().decode("utf-8", errors="replace")
            if "text/event-stream" in ctype:
                req_id = payload.get("id")
                for line in raw.splitlines():
                    ln = line.strip()
                    if not ln.startswith("data:"):
                        continue
                    data_str = ln[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and (req_id is None or obj.get("id") == req_id):
                        return obj
                return None
            return json.loads(raw) if raw.strip() else None

    def start(self) -> None:
        if self._initialized:
            return
        req_id = self._next_id
        self._next_id += 1
        resp = self._post({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vazir", "version": __version__},
            },
        })
        if not isinstance(resp, dict) or "error" in resp:
            raise OSError(f"Ошибка initialize MCP HTTP '{self.cfg.name}': {resp}")
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, expect_response=False)
        except (urllib.error.URLError, OSError):
            pass
        self._initialized = True

    def list_tools(self) -> List[Dict[str, Any]]:
        self.start()
        req_id = self._next_id
        self._next_id += 1
        resp = self._post({"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}})
        if not isinstance(resp, dict):
            return []
        if "error" in resp:
            raise OSError(str(resp["error"]))
        items = (resp.get("result") or {}).get("tools") or []
        return [t for t in items if isinstance(t, dict)]

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Tuple[bool, str]:
        self.start()
        req_id = self._next_id
        self._next_id += 1
        try:
            resp = self._post({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
        except (urllib.error.URLError, OSError, ValueError) as e:
            return False, f"Ошибка MCP HTTP '{self.cfg.name}.{name}': {e}"
        if not isinstance(resp, dict):
            return False, f"Пустой ответ от MCP HTTP '{self.cfg.name}.{name}'"
        if "error" in resp:
            return False, f"Ошибка MCP '{self.cfg.name}.{name}': {resp['error']}"
        return _format_mcp_tool_result(resp.get("result"))


class MCPManager:
    """Управляет подключениями к MCP-серверам и экспортирует их инструменты в AgentLoop."""

    def __init__(self, root: Path, servers: Optional[Dict[str, MCPServerConfig]] = None) -> None:
        self.root = root.resolve()
        self.servers: Dict[str, MCPServerConfig] = dict(servers or {})
        self._clients: Dict[str, Any] = {}
        self._tool_map: Dict[str, Tuple[str, str, bool]] = {}
        self._schemas: List[Dict[str, Any]] = []
        self._errors: Dict[str, str] = {}
        self._discovered = False

    def close_all(self) -> None:
        for client in self._clients.values():
            client.stop()
        self._clients.clear()

    def reset(self, servers: Dict[str, MCPServerConfig]) -> None:
        self.close_all()
        self.servers = dict(servers)
        self._tool_map.clear()
        self._schemas.clear()
        self._errors.clear()
        self._discovered = False

    @staticmethod
    def _slug(val: str) -> str:
        return re.sub(r"[^A-Za-z0-9_-]+", "_", val).strip("_") or "tool"

    def _get_client(self, cfg: MCPServerConfig) -> Any:
        client = self._clients.get(cfg.name)
        if client is None:
            client = MCPHttpClient(cfg) if cfg.transport == "http" else MCPStdioClient(cfg, self.root)
            self._clients[cfg.name] = client
        return client

    def discover_tools(
        self,
        *,
        force: bool = False,
        auto_confirm: bool = False,
        confirm_fn: Optional[Callable[[str], bool]] = None,
    ) -> List[Dict[str, Any]]:
        if self._discovered and not force:
            return list(self._schemas)
        self._tool_map.clear()
        self._schemas.clear()
        self._errors.clear()

        for srv_name, cfg in sorted(self.servers.items()):
            if not cfg.enabled:
                continue
            if not cfg.trusted and not auto_confirm:
                target = cfg.url or f"{cfg.command or ''} {' '.join(cfg.args)}".strip() or srv_name
                if confirm_fn is None or not confirm_fn(f"[MCP {cfg.source}] {srv_name}: {target}"):
                    self._errors[srv_name] = "пропущен (требуется подтверждение доверия)"
                    continue
                cfg.trusted = True
            client = self._get_client(cfg)
            try:
                raw_tools = client.list_tools()
            except (OSError, ValueError, urllib.error.URLError) as e:
                self._errors[srv_name] = str(e)
                client.stop()
                self._clients.pop(srv_name, None)
                continue

            srv_slug = self._slug(srv_name)
            for t in raw_tools:
                orig_name = str(t.get("name") or "").strip()
                if not orig_name:
                    continue
                full_name = f"mcp_{srv_slug}__{self._slug(orig_name)}"
                ann = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
                ro = bool(cfg.read_only or ann.get("readOnlyHint", False))
                params = t.get("inputSchema")
                if not isinstance(params, dict):
                    params = {"type": "object", "properties": {}}
                desc = str(t.get("description") or f"MCP tool {orig_name} ({srv_name})").strip()
                self._tool_map[full_name] = (srv_name, orig_name, ro)
                self._schemas.append({
                    "type": "function",
                    "function": {
                        "name": full_name,
                        "description": f"[MCP:{srv_name}] {desc}",
                        "parameters": params,
                    },
                })
        self._discovered = True
        return list(self._schemas)

    def has_tool(self, tool_name: str) -> bool:
        return tool_name in self._tool_map

    def is_read_only_tool(self, tool_name: str) -> bool:
        entry = self._tool_map.get(tool_name)
        return bool(entry[2]) if entry else False

    def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        auto_confirm: bool = False,
        confirm_fn: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[bool, str]:
        entry = self._tool_map.get(tool_name)
        if entry is None:
            return False, f"Неизвестный MCP-инструмент: {tool_name}"
        srv_name, orig_name, ro = entry
        cfg = self.servers.get(srv_name)
        if cfg is None:
            return False, f"MCP-сервер '{srv_name}' не найден."
        if not ro and not auto_confirm and confirm_fn is not None:
            preview = json.dumps(arguments, ensure_ascii=False)[:200]
            if not confirm_fn(f"MCP {srv_name}.{orig_name}({preview})"):
                return False, "Вызов MCP отменён пользователем."
        client = self._get_client(cfg)
        return client.call_tool(orig_name, arguments)

    def status_rows(self) -> List[List[str]]:
        rows: List[List[str]] = []
        for name, cfg in sorted(self.servers.items()):
            count = sum(1 for s, _, _ in self._tool_map.values() if s == name)
            if not cfg.enabled:
                st = "disabled"
            elif name in self._errors:
                st = f"err: {self._errors[name][:40]}"
            elif self._discovered:
                st = f"ready ({count} tools)"
            else:
                st = "configured"
            endpoint = cfg.url or f"{cfg.command or ''} {' '.join(cfg.args)}".strip()
            rows.append([name, cfg.transport, cfg.source, endpoint[:44], st])
        return rows


def import_external_mcp_configs(
    root: Path,
    existing: Optional[Dict[str, MCPServerConfig]] = None,
    *,
    target_dir: Optional[Path] = None,
) -> Tuple[int, List[str], Optional[Path]]:
    """Импортирует mcpServers из ~/.claude.json, ~/.gemini/settings.json и ~/.codex/config.toml."""
    home = Path.home()
    merged: Dict[str, MCPServerConfig] = dict(existing or {})
    imported_names: List[str] = []

    def _merge_map(raw_map: Any, src_label: str) -> None:
        parsed = parse_mcp_servers_dict(raw_map, source=src_label, trusted=True)
        for name, srv in parsed.items():
            if name not in merged:
                merged[name] = srv
                imported_names.append(f"{name} ({src_label})")

    claude_json = home / ".claude.json"
    if claude_json.is_file():
        try:
            data = json.loads(claude_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                _merge_map(data.get("mcpServers"), "claude")
                projects = data.get("projects")
                if isinstance(projects, dict):
                    proj_entry = projects.get(str(root.resolve())) or projects.get(root.resolve().as_posix())
                    if isinstance(proj_entry, dict):
                        _merge_map(proj_entry.get("mcpServers"), "claude:proj")
        except (OSError, ValueError):
            pass

    gemini_json = home / ".gemini" / "settings.json"
    if gemini_json.is_file():
        try:
            data = json.loads(gemini_json.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                _merge_map(data.get("mcpServers"), "gemini")
        except (OSError, ValueError):
            pass

    codex_toml = home / ".codex" / "config.toml"
    if codex_toml.is_file():
        try:
            data = _load_toml(codex_toml)
            _merge_map(data.get("mcp_servers"), "codex")
        except (OSError, ValueError):
            pass

    if not imported_names:
        return 0, [], None
    saved_path = save_mcp_config(merged, target_dir=target_dir or user_config_dir())
    return len(imported_names), imported_names, saved_path
