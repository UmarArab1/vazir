"""Песочница выполнения команд с проверкой префиксов и стримингом вывода (без print/input)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

from vazir.core.config import COMMAND_TIMEOUT, SAFE_COMMAND_PREFIXES, SHELL_META


class ExecutionRunner:
    """Выполняет проверочные команды с белым списком и поддержкой стриминга."""

    @staticmethod
    def is_trusted(cmd: str, extra_prefixes: Optional[Iterable[str]] = None) -> bool:
        clean = cmd.strip()
        if not clean or SHELL_META.search(clean):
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
    ) -> Tuple[bool, str]:
        if auto_confirm or cls.is_trusted(cmd, extra_prefixes):
            return True, ""
        if confirm_fn is None:
            return False, f"Execution denied: untrusted command '{cmd}' requires confirmation."
        if not confirm_fn(cmd):
            return False, "Execution cancelled by user."
        return True, ""

    @staticmethod
    def _terminate_process_tree(proc: Optional[subprocess.Popen[Any]]) -> None:
        if proc is None or proc.poll() is not None:
            return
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
            pass
        try:
            proc.kill()
        except OSError:
            pass

    @classmethod
    def run_command(
        cls,
        command: str,
        root: Path,
        *,
        timeout: int = COMMAND_TIMEOUT,
        extra_prefixes: Optional[Iterable[str]] = None,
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

        allowed, reason = cls._authorize(
            cmd,
            extra_prefixes=extra_prefixes,
            auto_confirm=auto_confirm,
            confirm_fn=confirm_fn,
        )
        if not allowed:
            return False, reason

        start = datetime.now()
        deadline = time.monotonic() + max(0.1, float(timeout))
        collected: List[str] = []
        timed_out = threading.Event()
        cancelled = threading.Event()
        done_ev = threading.Event()
        proc: Optional[subprocess.Popen[str]] = None
        watcher: Optional[threading.Thread] = None

        def _watchdog() -> None:
            while not done_ev.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    cancelled.set()
                    cls._terminate_process_tree(proc)
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out.set()
                    cls._terminate_process_tree(proc)
                    return
                wait_step = min(0.1, remaining) if cancel_event is not None else remaining
                done_ev.wait(wait_step)

        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=root,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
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
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            cls._terminate_process_tree(proc)
            if cancelled.is_set():
                return False, "❌ CANCELLED: Выполнение команды прервано пользователем."
            return False, f"❌ TIMEOUT: Превышен лимит времени выполнения ({timeout}с)."
        except OSError as e:
            return False, f"❌ SYSTEM ERROR: {e}"
        finally:
            done_ev.set()
            if watcher is not None:
                watcher.join(timeout=0.5)
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        if cancelled.is_set():
            return False, "❌ CANCELLED: Выполнение команды прервано пользователем."
        if timed_out.is_set():
            return False, f"❌ TIMEOUT: Превышен лимит времени выполнения ({timeout}с)."

        duration = (datetime.now() - start).total_seconds()
        ok = returncode == 0
        status = "✅ SUCCESS" if ok else "❌ FAILED"
        summary = [
            f"{status} (Completed in {duration:.1f}s, Exit Code: {returncode})",
            "\n--- COMMAND OUTPUT (TAIL) ---",
            *collected[-40:],
        ]
        return ok, "\n".join(summary)
