"""Песочница выполнения команд с проверкой префиксов и стримингом вывода (без print/input)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple, Union

from vazir.core.config import (
    COMMAND_TIMEOUT,
    DENIED_COMMAND_PATTERNS,
    SAFE_COMMAND_PREFIXES,
    SHELL_META,
)

_WIN_UNSAFE_CHARS = re.compile(r'[%^]')


class ExecutionRunner:
    """Выполняет проверочные команды с белым списком и поддержкой стриминга."""

    @staticmethod
    def is_denied(cmd: str, extra_patterns: Optional[Iterable[str]] = None) -> Optional[str]:
        norm = " ".join(cmd.strip().lower().split())
        if not norm:
            return None
        patterns = set(DENIED_COMMAND_PATTERNS)
        if extra_patterns:
            patterns |= set(extra_patterns)
        for pat in sorted(patterns):
            p_norm = " ".join(pat.strip().lower().split())
            if p_norm and p_norm in norm:
                return pat
        # Дополнительная защита от обхода пробелами/флагами (например `git -C . reset --hard`, `rm -rf /*`).
        try:
            tokens = [t.strip("\"'").lower() for t in shlex.split(cmd, posix=True)]
        except ValueError:
            tokens = norm.split()
        if tokens:
            head = Path(tokens[0]).name
            if head == "rm" and any(t.startswith("-") and "r" in t and "f" in t for t in tokens[1:]):
                if any(t in ("/", "/*", "~", "~/", "$home") for t in tokens[1:]):
                    return "rm -rf /"
            if head == "git":
                if "reset" in tokens and "--hard" in tokens:
                    return "git reset --hard"
                if "push" in tokens and ("--force" in tokens or "-f" in tokens):
                    return "git push --force"
                if "clean" in tokens and any(t.startswith("-") and "f" in t and "d" in t for t in tokens):
                    return "git clean -fd"
        return None

    @staticmethod
    def is_trusted(cmd: str, extra_prefixes: Optional[Iterable[str]] = None) -> bool:
        clean = cmd.strip()
        if not clean or SHELL_META.search(clean):
            return False
        if os.name == "nt" and _WIN_UNSAFE_CHARS.search(clean):
            return False
        prefixes = set(SAFE_COMMAND_PREFIXES)
        if extra_prefixes:
            prefixes |= set(extra_prefixes)
        return any(clean == p or clean.startswith(p + ' ') for p in prefixes)

    @classmethod
    def _authorize(
        cls,
        cmd: str,
        *,
        extra_prefixes: Optional[Iterable[str]] = None,
        auto_confirm: bool = False,
        confirm_fn: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[bool, str, bool]:
        trusted = cls.is_trusted(cmd, extra_prefixes)
        if auto_confirm or trusted:
            return True, "", trusted
        if confirm_fn is None:
            return False, f"Execution denied: untrusted command '{cmd}' requires confirmation.", False
        if not confirm_fn(cmd):
            return False, "Execution cancelled by user.", False
        return True, "", False

    @staticmethod
    def _prepare_exec(cmd: str, *, trusted: bool) -> Tuple[Union[str, List[str]], bool]:
        """Возвращает (popen_target, use_shell). Для доверенных команд предпочитает shell=False."""
        if not trusted:
            return cmd, True
        if os.name != "nt":
            try:
                args = shlex.split(cmd, posix=True)
            except ValueError:
                return cmd, True
            return (args, False) if args else (cmd, True)

        if "\\" not in cmd:
            try:
                args = shlex.split(cmd, posix=True)
            except ValueError:
                args = []
            if args:
                exe = shutil.which(args[0])
                if exe and not exe.lower().endswith((".bat", ".cmd")):
                    args[0] = exe
                    return args, False
        return cmd, True

    @staticmethod
    def _terminate_process_tree(proc: Optional[subprocess.Popen[Any]]) -> None:
        if proc is None:
            return
        try:
            if os.name == "nt":
                if proc.poll() is None:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=5,
                    )
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass

    @staticmethod
    def _with_tail(header: str, collected: Deque[str]) -> str:
        if not collected:
            return header
        return "\n".join([header, "\n--- COMMAND OUTPUT (TAIL) ---", *collected])

    @classmethod
    def run_command(
        cls,
        command: str,
        root: Path,
        *,
        timeout: int = COMMAND_TIMEOUT,
        extra_prefixes: Optional[Iterable[str]] = None,
        denied_patterns: Optional[Iterable[str]] = None,
        auto_confirm: bool = False,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        """Синхронный запуск команды с выводом хвоста и завершением дерева процессов при таймауте."""
        return cls.run_streaming(
            command,
            root,
            on_line=None,
            timeout=timeout,
            extra_prefixes=extra_prefixes,
            denied_patterns=denied_patterns,
            auto_confirm=auto_confirm,
            confirm_fn=confirm_fn,
            cancel_event=cancel_event,
        )

    @classmethod
    def run_streaming(
        cls,
        command: str,
        root: Path,
        *,
        on_line: Optional[Callable[[str], None]] = None,
        timeout: int = COMMAND_TIMEOUT,
        extra_prefixes: Optional[Iterable[str]] = None,
        denied_patterns: Optional[Iterable[str]] = None,
        auto_confirm: bool = False,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[bool, str]:
        """Запуск команды со стримингом строк вывода, отменой и завершением дерева процессов по таймауту."""
        cmd = command.strip()
        if not cmd:
            return False, "Empty command."
        if cancel_event is not None and cancel_event.is_set():
            return False, "❌ CANCELLED: Выполнение команды прервано пользователем."
        denied = cls.is_denied(cmd, denied_patterns)
        if denied is not None:
            return False, f"Execution denied: dangerous command pattern '{denied}'."

        allowed, reason, trusted = cls._authorize(
            cmd,
            extra_prefixes=extra_prefixes,
            auto_confirm=auto_confirm,
            confirm_fn=confirm_fn,
        )
        if not allowed:
            return False, reason

        popen_target, use_shell = cls._prepare_exec(cmd, trusted=trusted)
        env: Dict[str, str] = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")

        start = datetime.now()
        deadline = time.monotonic() + max(0.1, float(timeout))
        collected: Deque[str] = deque(maxlen=40)
        timed_out = threading.Event()
        cancelled = threading.Event()
        done_ev = threading.Event()
        proc_lock = threading.Lock()
        proc_reaped = False
        proc: Optional[subprocess.Popen[str]] = None
        watcher: Optional[threading.Thread] = None

        def _kill_unreaped() -> None:
            with proc_lock:
                if proc is not None and not proc_reaped:
                    cls._terminate_process_tree(proc)

        def _watchdog() -> None:
            while not done_ev.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    cancelled.set()
                    _kill_unreaped()
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out.set()
                    _kill_unreaped()
                    return
                wait_step = min(0.1, remaining) if cancel_event is not None else remaining
                done_ev.wait(wait_step)

        popen_kwargs: Dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen(
                popen_target,
                cwd=root,
                shell=use_shell,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                env=env,
                **popen_kwargs,
            )
            watcher = threading.Thread(target=_watchdog, daemon=True)
            watcher.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if timed_out.is_set() or cancelled.is_set():
                    break
                line = raw_line.rstrip('\r\n')
                if line:
                    collected.append(line)
                    if on_line is not None:
                        on_line(line)
            rem_wait = max(0.1, deadline - time.monotonic())
            proc.wait(timeout=rem_wait)
            with proc_lock:
                proc_reaped = True
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            _kill_unreaped()
            if cancelled.is_set():
                return False, cls._with_tail(
                    "❌ CANCELLED: Выполнение команды прервано пользователем.", collected
                )
            return False, cls._with_tail(
                f"❌ TIMEOUT: Превышен лимит времени выполнения ({timeout}с).", collected
            )
        except OSError as e:
            return False, f"❌ SYSTEM ERROR: {e}"
        finally:
            done_ev.set()
            if watcher is not None:
                watcher.join(timeout=0.5)
            if proc is not None:
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                with proc_lock:
                    if not proc_reaped:
                        cls._terminate_process_tree(proc)
                        try:
                            proc.wait(timeout=1)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                        proc_reaped = True

        if cancelled.is_set():
            return False, cls._with_tail(
                "❌ CANCELLED: Выполнение команды прервано пользователем.", collected
            )
        if timed_out.is_set():
            return False, cls._with_tail(
                f"❌ TIMEOUT: Превышен лимит времени выполнения ({timeout}с).", collected
            )

        duration = (datetime.now() - start).total_seconds()
        ok = returncode == 0
        status = "✅ SUCCESS" if ok else "❌ FAILED"
        return ok, cls._with_tail(
            f"{status} (Completed in {duration:.1f}s, Exit Code: {returncode})", collected
        )