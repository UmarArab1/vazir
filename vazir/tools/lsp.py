"""Лёгкий zero-dependency LSP-клиент для Python / TS / Go / Rust / C++ / Java / Dart и др."""

from __future__ import annotations

import ast
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from vazir.core.security import resolve_inside

# Карта: расширение файла -> (language_id, варианты команд запуска сервера)
SERVER_SPECS: Dict[str, Tuple[str, List[List[str]]]] = {
    '.py': ('python', [['pyright-langserver', '--stdio'], ['basedpyright-langserver', '--stdio'], ['pylsp']]),
    '.pyi': ('python', [['pyright-langserver', '--stdio'], ['basedpyright-langserver', '--stdio'], ['pylsp']]),
    '.ts': ('typescript', [['typescript-language-server', '--stdio']]),
    '.mts': ('typescript', [['typescript-language-server', '--stdio']]),
    '.cts': ('typescript', [['typescript-language-server', '--stdio']]),
    '.tsx': ('typescriptreact', [['typescript-language-server', '--stdio']]),
    '.js': ('javascript', [['typescript-language-server', '--stdio']]),
    '.mjs': ('javascript', [['typescript-language-server', '--stdio']]),
    '.cjs': ('javascript', [['typescript-language-server', '--stdio']]),
    '.jsx': ('javascriptreact', [['typescript-language-server', '--stdio']]),
    '.vue': ('vue', [['vue-language-server', '--stdio'], ['vls']]),
    '.svelte': ('svelte', [['svelteserver', '--stdio']]),
    '.rs': ('rust', [['rust-analyzer']]),
    '.go': ('go', [['gopls']]),
    '.c': ('c', [['clangd'], ['ccls']]),
    '.h': ('c', [['clangd'], ['ccls']]),
    '.cpp': ('cpp', [['clangd'], ['ccls']]),
    '.cc': ('cpp', [['clangd'], ['ccls']]),
    '.cxx': ('cpp', [['clangd'], ['ccls']]),
    '.hpp': ('cpp', [['clangd'], ['ccls']]),
    '.hh': ('cpp', [['clangd'], ['ccls']]),
    '.hxx': ('cpp', [['clangd'], ['ccls']]),
    '.zig': ('zig', [['zls']]),
    '.java': ('java', [['jdtls']]),
    '.kt': ('kotlin', [['kotlin-language-server']]),
    '.kts': ('kotlin', [['kotlin-language-server']]),
    '.scala': ('scala', [['metals']]),
    '.sc': ('scala', [['metals']]),
    '.cs': ('csharp', [['csharp-ls'], ['OmniSharp', '-lsp']]),
    '.dart': ('dart', [['dart', 'language-server', '--protocol=lsp']]),
    '.swift': ('swift', [['sourcekit-lsp']]),
    '.php': ('php', [['intelephense', '--stdio'], ['phpactor', 'language-server']]),
    '.rb': ('ruby', [['ruby-lsp'], ['solargraph', 'stdio']]),
    '.lua': ('lua', [['lua-language-server']]),
    '.ex': ('elixir', [['elixir-ls']]),
    '.exs': ('elixir', [['elixir-ls']]),
    '.hs': ('haskell', [['haskell-language-server-wrapper', '--lsp']]),
    '.sh': ('shellscript', [['bash-language-server', 'start']]),
    '.bash': ('shellscript', [['bash-language-server', 'start']]),
    '.html': ('html', [['vscode-html-language-server', '--stdio']]),
    '.htm': ('html', [['vscode-html-language-server', '--stdio']]),
    '.css': ('css', [['vscode-css-language-server', '--stdio']]),
    '.scss': ('scss', [['vscode-css-language-server', '--stdio']]),
    '.less': ('less', [['vscode-css-language-server', '--stdio']]),
    '.json': ('json', [['vscode-json-language-server', '--stdio']]),
    '.jsonc': ('jsonc', [['vscode-json-language-server', '--stdio']]),
    '.yaml': ('yaml', [['yaml-language-server', '--stdio']]),
    '.yml': ('yaml', [['yaml-language-server', '--stdio']]),
    '.toml': ('toml', [['taplo', 'lsp', 'stdio']]),
    '.sql': ('sql', [['sqls'], ['sql-language-server', 'up', '--method', 'stdio']]),
    '.xml': ('xml', [['lemminx']]),
    '.proto': ('proto', [['protols']]),
    '.md': ('markdown', [['marksman', 'server']]),
}

SEVERITY_LABELS = {
    1: "ERROR",
    2: "WARNING",
    3: "INFO",
    4: "HINT",
}

_ORIG_WHICH = shutil.which


def _path_binary_names() -> Optional[set[str]]:
    raw_path = os.environ.get("PATH", "")
    if not raw_path:
        return set()
    names: set[str] = set()
    is_win = os.name == "nt"
    for directory in raw_path.split(os.pathsep):
        if not directory:
            continue
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    low = entry.name.lower()
                    names.add(low)
                    if is_win and "." in low:
                        names.add(low.rsplit(".", 1)[0])
        except OSError:
            continue
    return names


@dataclass
class LSPDiagnostic:
    """Нормализованная диагностика от LSP-сервера."""

    path: str
    line: int
    column: int
    severity: str
    message: str
    source: str = ""

    def format(self) -> str:
        src = f"[{self.source}] " if self.source else ""
        return f"{self.path}:{self.line}:{self.column}: {self.severity}: {src}{self.message}"


class LSPClient:
    """Минимальный JSON-RPC stdio-клиент для получения диагностик и навигации по коду."""

    def __init__(self, command: List[str], root: Path, *, timeout: float = 5.0) -> None:
        self.command = command
        self.root = root.resolve()
        self.timeout = timeout
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._inbox: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._reader: Optional[threading.Thread] = None
        self._next_id = 1
        self._versions: Dict[str, int] = {}
        self._last_timed_out = False

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.is_alive():
            return
        self._inbox = queue.Queue()
        self._versions.clear()
        self._proc = subprocess.Popen(
            self.command,
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()
        try:
            self._request("initialize", {
                "processId": None,
                "rootUri": self.root.as_uri(),
                "rootPath": str(self.root),
                "workspaceFolders": [{"uri": self.root.as_uri(), "name": self.root.name}],
                "capabilities": {},
            })
            self._notify("initialized", {})
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        if self._proc is None:
            return
        proc = self._proc
        try:
            if self.is_alive():
                self._request("shutdown", None, timeout=1.5)
                self._notify("exit", None)
        except OSError:
            pass
        finally:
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
            self._versions.clear()

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._inbox.put(None)
            return
        try:
            while True:
                content_length: Optional[int] = None
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        self._inbox.put(None)
                        return
                    if line in (b'\r\n', b'\n'):
                        break
                    decoded = line.decode('ascii', errors='ignore').strip()
                    if decoded.lower().startswith('content-length:'):
                        try:
                            content_length = int(decoded.split(':', 1)[1].strip())
                        except ValueError:
                            content_length = None
                if content_length is None or content_length <= 0:
                    continue
                raw = proc.stdout.read(content_length)
                if not raw:
                    self._inbox.put(None)
                    return
                try:
                    msg = json.loads(raw.decode('utf-8', errors='replace'))
                except json.JSONDecodeError:
                    continue
                self._inbox.put(msg)
        except OSError:
            self._inbox.put(None)

    def _send(self, payload: Dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise OSError("LSP process is not running")
        body = json.dumps(payload).encode('utf-8')
        header = f"Content-Length: {len(body)}\r\n\r\n".encode('ascii')
        self._proc.stdin.write(header + body)
        self._proc.stdin.flush()

    def _reply_server_request(self, msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if req_id is None or not method:
            return
        if method == "workspace/configuration":
            items = (msg.get("params") or {}).get("items") or []
            result: Any = [{} for _ in items]
        elif method == "workspace/workspaceFolders":
            result = [{"uri": self.root.as_uri(), "name": self.root.name}]
        else:
            result = None
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
        except OSError:
            pass

    def _read_message(self, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        wait_s = self.timeout if timeout is None else timeout
        try:
            msg = self._inbox.get(timeout=wait_s)
        except queue.Empty:
            return None
        if msg is not None and "id" in msg and "method" in msg:
            self._reply_server_request(msg)
        return msg

    def _notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(
        self,
        method: str,
        params: Any,
        *,
        timeout: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        wait_total = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.05, wait_total)
        for _ in range(1000):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            msg = self._read_message(timeout=remaining)
            if msg is None:
                return None
            if msg.get("id") == req_id and "method" not in msg:
                return msg
        return None

    def _ensure_document_open(self, file_path: Path, language_id: str) -> Tuple[str, int]:
        text = file_path.read_text(encoding='utf-8', errors='replace')
        self.start()
        uri = file_path.resolve().as_uri()
        if uri not in self._versions:
            ver = 1
            self._versions[uri] = ver
            self._notify("textDocument/didOpen", {
                "textDocument": {
                    "uri": uri,
                    "languageId": language_id,
                    "version": ver,
                    "text": text,
                }
            })
        else:
            ver = self._versions[uri] + 1
            self._versions[uri] = ver
            self._notify("textDocument/didChange", {
                "textDocument": {"uri": uri, "version": ver},
                "contentChanges": [{"text": text}],
            })
        return uri, ver

    def check_file(self, file_path: Path, language_id: str, max_messages: int = 500) -> List[LSPDiagnostic]:
        """Открывает или обновляет файл в LSP-сервере и ждёт publishDiagnostics."""
        self._last_timed_out = False
        uri, expected_ver = self._ensure_document_open(file_path, language_id)

        rel = file_path.resolve().relative_to(self.root).as_posix()
        deadline = time.monotonic() + max(0.05, self.timeout)
        for _ in range(max_messages):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            msg = self._read_message(timeout=remaining)
            if msg is None:
                break
            if msg.get("method") == "textDocument/publishDiagnostics":
                params = msg.get("params", {})
                if params.get("uri") != uri:
                    continue
                diag_ver = params.get("version")
                if diag_ver is not None and int(diag_ver) != expected_ver:
                    continue
                return [
                    LSPDiagnostic(
                        path=rel,
                        line=int(d.get("range", {}).get("start", {}).get("line", 0)) + 1,
                        column=int(d.get("range", {}).get("start", {}).get("character", 0)) + 1,
                        severity=SEVERITY_LABELS.get(int(d.get("severity", 1)), "ERROR"),
                        message=str(d.get("message", "")),
                        source=str(d.get("source", "")),
                    )
                    for d in params.get("diagnostics", [])
                ]
        self._last_timed_out = True
        return []

    def get_symbols(self, file_path: Path, language_id: str) -> List[Dict[str, Any]]:
        uri, _ = self._ensure_document_open(file_path, language_id)
        resp = self._request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
        result = resp.get("result") if isinstance(resp, dict) else None
        return result if isinstance(result, list) else []

    def find_definition(self, file_path: Path, language_id: str, line: int, column: int) -> List[Dict[str, Any]]:
        uri, _ = self._ensure_document_open(file_path, language_id)
        resp = self._request("textDocument/definition", {
            "textDocument": {"uri": uri},
            "position": {"line": max(0, line - 1), "character": max(0, column - 1)},
        })
        result = resp.get("result") if isinstance(resp, dict) else None
        if isinstance(result, dict):
            return [result]
        return result if isinstance(result, list) else []

    def find_references(
        self,
        file_path: Path,
        language_id: str,
        line: int,
        column: int,
        *,
        include_declaration: bool = True,
    ) -> List[Dict[str, Any]]:
        uri, _ = self._ensure_document_open(file_path, language_id)
        resp = self._request("textDocument/references", {
            "textDocument": {"uri": uri},
            "position": {"line": max(0, line - 1), "character": max(0, column - 1)},
            "context": {"includeDeclaration": include_declaration},
        })
        result = resp.get("result") if isinstance(resp, dict) else None
        return result if isinstance(result, list) else []


_SYMBOL_KINDS: Dict[int, str] = {
    1: "file",
    2: "module",
    3: "namespace",
    4: "package",
    5: "class",
    6: "method",
    7: "property",
    8: "field",
    9: "constructor",
    10: "enum",
    11: "interface",
    12: "function",
    13: "var",
    14: "const",
    15: "string",
    22: "enum_member",
    23: "struct",
    24: "event",
    25: "operator",
    26: "type_param",
}


def _format_python_symbols_ast(file_path: Path) -> Tuple[bool, str]:
    try:
        src = file_path.read_text(encoding='utf-8', errors='replace')
        tree = ast.parse(src)
    except (OSError, SyntaxError) as e:
        return False, f"Ошибка разбора {file_path.name}: {e}"
    lines: List[str] = []

    def _walk(nodes: List[ast.stmt], indent: int = 0) -> None:
        pad = "  " * indent
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                end = getattr(node, "end_lineno", node.lineno) or node.lineno
                lines.append(f"{pad}class {node.name}  [L{node.lineno}-{end}]")
                _walk(node.body, indent + 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", node.lineno) or node.lineno
                kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                lines.append(f"{pad}{kind} {node.name}  [L{node.lineno}-{end}]")

    _walk(tree.body)
    return True, "\n".join(lines) if lines else "Символов не найдено."


class LSPManager:
    """Автоматически определяет доступные LSP-серверы и переиспользует клиентов по командам."""

    def __init__(self, root: Path, *, timeout: float = 5.0) -> None:
        self.root = root.resolve()
        self.timeout = timeout
        self._clients: Dict[str, LSPClient] = {}

    def close_all(self) -> None:
        for client in self._clients.values():
            client.stop()
        self._clients.clear()

    def _uri_to_rel(self, uri: str) -> str:
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme != "file":
            return uri
        raw_path = urllib.request.url2pathname(urllib.parse.unquote(parsed.path))
        try:
            p = Path(raw_path).resolve()
            return p.relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return raw_path

    @staticmethod
    def _client_key(cmd: List[str]) -> str:
        return "\0".join(cmd)

    def _get_client_for(self, rel: str) -> Tuple[Optional[Path], Optional[str], Optional[LSPClient], str]:
        target = resolve_inside(self.root, rel)
        if target is None or not target.is_file():
            return None, None, None, f"Файл недоступен: {rel}"
        resolved = self.resolve_server(target)
        if resolved is None:
            return target, None, None, f"LSP-сервер для {target.suffix or 'файла'} не установлен."
        language_id, cmd = resolved
        key = self._client_key(cmd)
        client = self._clients.get(key)
        if client is None or client.command != cmd:
            if client is not None:
                client.stop()
            client = LSPClient(cmd, self.root, timeout=self.timeout)
            self._clients[key] = client
        return target, language_id, client, ""

    def _drop_client(self, client: LSPClient) -> None:
        client.stop()
        self._clients.pop(self._client_key(client.command), None)

    def _format_locations(self, locs: List[Dict[str, Any]]) -> str:
        if not locs:
            return "Совпадений не найдено."
        lines: List[str] = []
        for item in locs[:100]:
            uri = str(item.get("uri") or item.get("targetUri") or "")
            rng = item.get("range") or item.get("targetSelectionRange") or item.get("targetRange") or {}
            start = rng.get("start") or {}
            ln = int(start.get("line", 0)) + 1
            col = int(start.get("character", 0)) + 1
            lines.append(f"{self._uri_to_rel(uri)}:{ln}:{col}")
        if len(locs) > 100:
            lines.append(f"... (показаны первые 100 из {len(locs)})")
        return "\n".join(lines)

    def get_symbols(self, rel: str) -> Tuple[bool, str]:
        target, language_id, client, err = self._get_client_for(rel)
        if target is None:
            return False, err
        if client is None or language_id is None:
            if target.suffix.lower() == ".py":
                return _format_python_symbols_ast(target)
            return False, err
        try:
            raw_syms = client.get_symbols(target, language_id)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._drop_client(client)
            if target.suffix.lower() == ".py":
                return _format_python_symbols_ast(target)
            return False, f"Ошибка LSP get_symbols: {e}"
        if not raw_syms and target.suffix.lower() == ".py":
            return _format_python_symbols_ast(target)
        if not raw_syms:
            return True, "Символов не найдено."
        lines: List[str] = []

        def _fmt(items: List[Dict[str, Any]], indent: int = 0) -> None:
            pad = "  " * indent
            for sym in items:
                name = str(sym.get("name", ""))
                kind = _SYMBOL_KINDS.get(int(sym.get("kind", 0)), "sym")
                rng = sym.get("range") or (sym.get("location") or {}).get("range") or {}
                s_ln = int((rng.get("start") or {}).get("line", 0)) + 1
                e_ln = int((rng.get("end") or {}).get("line", 0)) + 1
                lines.append(f"{pad}{kind} {name}  [L{s_ln}-{e_ln}]")
                children = sym.get("children")
                if isinstance(children, list) and children:
                    _fmt(children, indent + 1)

        _fmt(raw_syms)
        return True, "\n".join(lines)

    def find_definition(self, rel: str, line: int, column: int = 1) -> Tuple[bool, str]:
        target, language_id, client, err = self._get_client_for(rel)
        if target is None or client is None or language_id is None:
            return False, err
        try:
            locs = client.find_definition(target, language_id, line, column)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._drop_client(client)
            return False, f"Ошибка LSP find_definition: {e}"
        return True, self._format_locations(locs)

    def find_references(self, rel: str, line: int, column: int = 1) -> Tuple[bool, str]:
        target, language_id, client, err = self._get_client_for(rel)
        if target is None or client is None or language_id is None:
            return False, err
        try:
            locs = client.find_references(target, language_id, line, column)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._drop_client(client)
            return False, f"Ошибка LSP find_references: {e}"
        return True, self._format_locations(locs)

    @staticmethod
    def available_servers() -> Dict[str, List[str]]:
        """Возвращает карту language_id -> найденная команда запуска."""
        found: Dict[str, List[str]] = {}
        path_names = _path_binary_names() if shutil.which is _ORIG_WHICH else None
        which_cache: Dict[str, bool] = {}
        for language_id, candidates in SERVER_SPECS.values():
            if language_id in found:
                continue
            for cmd in candidates:
                exe = cmd[0]
                if path_names is not None and exe.lower() not in path_names:
                    continue
                ok = which_cache.get(exe)
                if ok is None:
                    ok = shutil.which(exe) is not None
                    which_cache[exe] = ok
                if ok:
                    found[language_id] = cmd
                    break
        return found

    def resolve_server(self, file_path: Path) -> Optional[Tuple[str, List[str]]]:
        spec = SERVER_SPECS.get(file_path.suffix.lower())
        if spec is None:
            return None
        language_id, candidates = spec
        for cmd in candidates:
            if shutil.which(cmd[0]) is not None:
                return language_id, cmd
        return None

    def check_file(self, rel: str) -> Tuple[bool, List[LSPDiagnostic], str]:
        """Запускает проверку файла доступным LSP-сервером (graceful fallback)."""
        target, language_id, client, err = self._get_client_for(rel)
        if target is None:
            return False, [], f"Файл недоступен для LSP-проверки: {rel}"
        if client is None or language_id is None:
            return True, [], f"LSP-сервер для {target.suffix or 'файла'} не установлен — проверка пропущена."

        try:
            diagnostics = client.check_file(target, language_id)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            self._drop_client(client)
            return False, [], f"Ошибка LSP ({client.command[0]}): {e}"

        errors = [d for d in diagnostics if d.severity == "ERROR"]
        ok = not errors
        if client._last_timed_out:
            status = f"LSP ({client.command[0]}): тайм-аут ожидания диагностик"
        elif not diagnostics:
            status = f"LSP ({client.command[0]}): OK"
        else:
            status = (
                f"LSP ({client.command[0]}): "
                f"{len(errors)} ошибок, {len(diagnostics) - len(errors)} прочих диагностик"
            )
        return ok, diagnostics, status