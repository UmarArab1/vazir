"""Системный интерактивный терминал для Web UI (как в VS Code): PTY на POSIX, ConPTY/pipe на Windows."""

from __future__ import annotations

import collections
import errno
import os
import select
import shutil
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

try:
    import fcntl
    import pty
    import struct
    import termios

    _HAS_POSIX_PTY = os.name == "posix"
except ImportError:
    _HAS_POSIX_PTY = False

try:
    from winpty import PtyProcess as _WinPtyProcess  # type: ignore[import-not-found]

    _HAS_WINPTY = os.name == "nt"
except ImportError:
    _WinPtyProcess = None
    _HAS_WINPTY = False

_MAX_SCROLLBACK_CHARS = 64_000


def detect_available_shells() -> List[Dict[str, str]]:
    """Возвращает список доступных системных оболочек на текущей ОС."""
    found: List[Dict[str, str]] = []
    seen_paths: set[str] = set()

    def _add(shell_id: str, label: str, exe: Optional[str]) -> None:
        if not exe:
            return
        norm = os.path.normcase(os.path.abspath(exe))
        if norm in seen_paths or not os.path.isfile(exe):
            return
        seen_paths.add(norm)
        found.append({"id": shell_id, "label": label, "path": exe})

    if os.name == "nt":
        _add("pwsh", "PowerShell 7", shutil.which("pwsh"))
        _add("powershell", "PowerShell", shutil.which("powershell"))
        _add("cmd", "Command Prompt", shutil.which("cmd") or os.environ.get("COMSPEC"))
        git_bash = r"C:\Program Files\Git\bin\bash.exe"
        if os.path.isfile(git_bash):
            _add("git-bash", "Git Bash", git_bash)
        else:
            _add("bash", "Bash", shutil.which("bash"))
        _add("wsl", "WSL", shutil.which("wsl"))
    else:
        env_shell = os.environ.get("SHELL", "").strip()
        if env_shell and os.path.isfile(env_shell):
            _add(Path(env_shell).name, Path(env_shell).name, env_shell)
        for name, label in (("zsh", "zsh"), ("bash", "bash"), ("fish", "fish"), ("sh", "sh")):
            _add(name, label, shutil.which(name))

    return found


def _build_shell_argv(shell_info: Dict[str, str], *, use_pty: bool) -> List[str]:
    sid = shell_info["id"].lower()
    path = shell_info["path"]
    if os.name == "nt":
        if sid in ("pwsh", "powershell"):
            if use_pty:
                return [path, "-NoLogo"]
            return [path, "-NoLogo", "-NoExit", "-Command", "-"]
        if sid == "cmd":
            if use_pty:
                return [path, "/Q"]
            return [path, "/Q", "/K", "chcp 65001 >nul"]
        if sid in ("git-bash", "bash"):
            return [path, "-i"]
        if sid == "wsl":
            return [path]
        return [path]
    if sid in ("bash", "zsh", "fish"):
        return [path, "-i"]
    return [path]


class SystemTerminalSession:
    """Постоянная сессия системного терминала с кольцевым буфером scrollback."""

    def __init__(
        self,
        cwd: Path,
        *,
        on_output: Optional[Callable[[str], None]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.cwd: Path = cwd.resolve()
        self._on_output = on_output
        self._on_exit = on_exit
        self._shell_id: str = ""
        self._shell_label: str = ""
        self._backend: str = ""
        self._running: bool = False
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._pty_master: Optional[int] = None
        self._winpty: Optional[Any] = None
        self._reader: Optional[threading.Thread] = None
        self._scrollback: Deque[str] = collections.deque()
        self._scrollback_len: int = 0
        self._cols: int = 100
        self._rows: int = 24
        self._gen: int = 0

    def _append_output(self, chunk: str) -> None:
        if not chunk:
            return
        with self._lock:
            self._scrollback.append(chunk)
            self._scrollback_len += len(chunk)
            while self._scrollback_len > _MAX_SCROLLBACK_CHARS and self._scrollback:
                dropped = self._scrollback.popleft()
                self._scrollback_len -= len(dropped)
        if self._on_output is not None:
            try:
                self._on_output(chunk)
            except Exception:
                pass

    def get_scrollback(self) -> str:
        with self._lock:
            return "".join(self._scrollback)

    def clear_scrollback(self) -> None:
        with self._lock:
            self._scrollback.clear()
            self._scrollback_len = 0

    def _pick_shell(self, shell_id: str = "") -> Optional[Dict[str, str]]:
        shells = detect_available_shells()
        if not shells:
            return None
        if shell_id:
            low = shell_id.strip().lower()
            for s in shells:
                if s["id"].lower() == low or s["label"].lower() == low:
                    return s
        return shells[0]

    def start(self, shell_id: str = "", cwd: Optional[Path] = None) -> Tuple[bool, str]:
        with self._lock:
            if cwd is not None and cwd.is_dir():
                self.cwd = cwd.resolve()
            if self._running and (not shell_id or shell_id.lower() == self._shell_id.lower()):
                return True, f"Терминал уже запущен ({self._shell_label})."
        self.stop()

        shell_info = self._pick_shell(shell_id)
        if shell_info is None:
            return False, "Не найдена ни одна системная оболочка."

        env = os.environ.copy()
        env.setdefault("TERM", "xterm-256color")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("COLORTERM", "truecolor")

        with self._lock:
            self._gen += 1
            gen = self._gen
            self._shell_id = shell_info["id"]
            self._shell_label = shell_info["label"]
            target_cwd = self.cwd

        # 1. POSIX PTY
        if _HAS_POSIX_PTY:
            try:
                master_fd, slave_fd = pty.openpty()
                try:
                    ws = struct.pack("HHHH", self._rows, self._cols, 0, 0)
                    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, ws)
                except OSError:
                    pass
                argv = _build_shell_argv(shell_info, use_pty=True)
                proc = subprocess.Popen(
                    argv,
                    cwd=target_cwd,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    env=env,
                    start_new_session=True,
                    close_fds=True,
                )
                os.close(slave_fd)
                with self._lock:
                    self._proc = proc
                    self._pty_master = master_fd
                    self._backend = "pty"
                    self._running = True
                t = threading.Thread(target=self._read_posix_pty, args=(gen, master_fd, proc), daemon=True, name="vazir-pty")
                self._reader = t
                t.start()
                return True, f"Запущен {shell_info['label']} (PTY)"
            except OSError:
                pass

        # 2. Windows ConPTY (опциональный pywinpty)
        if _HAS_WINPTY and _WinPtyProcess is not None:
            try:
                argv = _build_shell_argv(shell_info, use_pty=True)
                wp = _WinPtyProcess.spawn(argv, cwd=str(target_cwd), env=env, dimensions=(self._rows, self._cols))
                with self._lock:
                    self._winpty = wp
                    self._backend = "conpty"
                    self._running = True
                t = threading.Thread(target=self._read_winpty, args=(gen, wp), daemon=True, name="vazir-conpty")
                self._reader = t
                t.start()
                return True, f"Запущен {shell_info['label']} (ConPTY)"
            except Exception:
                pass

        # 3. Кроссплатформенный persistent interactive subprocess (zero-dep stdlib)
        argv = _build_shell_argv(shell_info, use_pty=False)
        popen_kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(
                argv,
                cwd=target_cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                bufsize=0,
                **popen_kwargs,
            )
        except OSError as exc:
            return False, f"Не удалось запустить {shell_info['label']}: {exc}"

        with self._lock:
            self._proc = proc
            self._backend = "pipe"
            self._running = True

        if shell_info["id"] in ("pwsh", "powershell"):
            self._write_raw_pipe(
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
                "$OutputEncoding = [System.Text.Encoding]::UTF8\r\n"
            )
            self._write_raw_pipe("Write-Host \"PS $PWD> \" -NoNewline\r\n")

        t = threading.Thread(target=self._read_pipe, args=(gen, proc), daemon=True, name="vazir-term-pipe")
        self._reader = t
        t.start()
        return True, f"Запущен {shell_info['label']} (интерактивный)"

    def _finish_gen(self, gen: int, code: int) -> None:
        notify = False
        with self._lock:
            if gen == self._gen:
                self._running = False
                self._proc = None
                self._pty_master = None
                self._winpty = None
                notify = True
        if notify and self._on_exit is not None:
            try:
                self._on_exit(code)
            except Exception:
                pass

    def _read_posix_pty(self, gen: int, master_fd: int, proc: subprocess.Popen[bytes]) -> None:
        exit_code = 0
        try:
            while True:
                r, _, _ = select.select([master_fd], [], [], 0.25)
                if r:
                    try:
                        raw = os.read(master_fd, 4096)
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            break
                        raise
                    if not raw:
                        break
                    self._append_output(raw.decode("utf-8", errors="replace"))
                elif proc.poll() is not None:
                    break
            exit_code = proc.poll() or 0
        except OSError:
            exit_code = proc.poll() or 0
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass
            self._finish_gen(gen, exit_code)

    def _read_winpty(self, gen: int, wp: Any) -> None:
        try:
            while wp.isalive():
                chunk = wp.read(4096)
                if chunk:
                    self._append_output(str(chunk))
        except Exception:
            pass
        finally:
            self._finish_gen(gen, 0)

    def _read_pipe(self, gen: int, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        try:
            while stdout is not None:
                raw = stdout.read1(4096) if hasattr(stdout, "read1") else stdout.read(1024)
                if not raw:
                    break
                self._append_output(raw.decode("utf-8", errors="replace"))
        except OSError:
            pass
        finally:
            code = proc.poll()
            self._finish_gen(gen, 0 if code is None else code)

    def _write_raw_pipe(self, data: str) -> bool:
        with self._lock:
            proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write(data.encode("utf-8", errors="replace"))
            proc.stdin.flush()
            return True
        except OSError:
            return False

    def write(self, data: str, *, append_newline: bool = False) -> Tuple[bool, str]:
        with self._lock:
            running = self._running
            backend = self._backend
            master_fd = self._pty_master
            wp = self._winpty
            shell_id = self._shell_id
        if not running:
            return False, "Терминал не запущен."
        payload = str(data or "")
        if append_newline:
            eol = "\r\n" if (os.name == "nt" and backend == "pipe") else "\r"
            if not payload.endswith(("\n", "\r")):
                payload += eol
        try:
            if backend == "pty" and master_fd is not None:
                os.write(master_fd, payload.encode("utf-8", errors="replace"))
                return True, ""
            if backend == "conpty" and wp is not None:
                wp.write(payload)
                return True, ""
            if backend == "pipe":
                if append_newline and shell_id in ("pwsh", "powershell"):
                    raw_cmd = data.rstrip("\r\n")
                    # В режиме pipe PowerShell не печатает сам эхо-промпт, добавляем короткий индикатор после команды
                    self._append_output(f"{raw_cmd}\n")
                    wrapped = (
                        f"{raw_cmd}\r\n"
                        "Write-Host \"PS $PWD> \" -NoNewline\r\n"
                    ) if raw_cmd.strip() else "Write-Host \"PS $PWD> \" -NoNewline\r\n"
                    return (self._write_raw_pipe(wrapped), "")
                if append_newline and shell_id == "cmd":
                    return (self._write_raw_pipe(payload), "")
                return (self._write_raw_pipe(payload), "")
        except OSError as exc:
            return False, f"Ошибка записи в терминал: {exc}"
        return False, "Терминал недоступен."

    def interrupt(self) -> Tuple[bool, str]:
        """Отправляет Ctrl+C активному процессу в терминале."""
        with self._lock:
            running = self._running
            backend = self._backend
            proc = self._proc
        if not running:
            return False, "Терминал не запущен."
        if backend in ("pty", "conpty"):
            return self.write("\x03", append_newline=False)
        if proc is not None and proc.poll() is None:
            try:
                if os.name == "nt":
                    os.kill(proc.pid, signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(proc.pid, signal.SIGINT)
                return True, "Отправлен сигнал прерывания."
            except OSError:
                return False, "Не удалось отправить Ctrl+C."
        return False, "Процесс уже завершён."

    def resize(self, cols: int, rows: int) -> None:
        c = max(20, min(400, int(cols or 100)))
        r = max(5, min(120, int(rows or 24)))
        with self._lock:
            self._cols = c
            self._rows = r
            backend = self._backend
            master_fd = self._pty_master
            wp = self._winpty
        if backend == "pty" and master_fd is not None and _HAS_POSIX_PTY:
            try:
                fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
            except OSError:
                pass
        elif backend == "conpty" and wp is not None:
            try:
                wp.setwinsize(r, c)
            except Exception:
                pass

    def change_dir(self, new_cwd: Path) -> None:
        if not new_cwd.is_dir():
            return
        resolved = new_cwd.resolve()
        with self._lock:
            self.cwd = resolved
            running = self._running
            shell_id = self._shell_id
        if not running:
            return
        if shell_id in ("pwsh", "powershell"):
            escaped = str(resolved).replace("'", "''")
            self.write(f"Set-Location -LiteralPath '{escaped}'", append_newline=True)
        elif shell_id == "cmd":
            self.write(f'cd /d "{resolved}"', append_newline=True)
        else:
            escaped = str(resolved).replace("'", "'\"'\"'")
            self.write(f"cd '{escaped}'", append_newline=True)

    def restart(self, shell_id: str = "", cwd: Optional[Path] = None) -> Tuple[bool, str]:
        target_shell = shell_id or self._shell_id
        self.stop()
        self.clear_scrollback()
        return self.start(target_shell, cwd=cwd or self.cwd)

    def stop(self) -> Tuple[bool, str]:
        with self._lock:
            proc = self._proc
            master_fd = self._pty_master
            wp = self._winpty
            was_running = self._running
            self._gen += 1
            self._running = False
            self._proc = None
            self._pty_master = None
            self._winpty = None
        if wp is not None:
            try:
                wp.terminate(force=True)
            except Exception:
                pass
        if master_fd is not None:
            try:
                os.close(master_fd)
            except OSError:
                pass
        if proc is not None and proc.poll() is None:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=5,
                    )
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                except OSError:
                    pass
        return True, "Терминал остановлен." if was_running else "Терминал не был запущен."

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "running": self._running,
                "shell_id": self._shell_id,
                "shell_label": self._shell_label,
                "backend": self._backend,
                "cwd": str(self.cwd),
                "shells": detect_available_shells(),
                "scrollback": "".join(self._scrollback),
            }
