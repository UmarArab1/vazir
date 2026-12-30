"""Песочница выполнения команд с проверкой префиксов и стримингом вывода (без print/input)."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

from vazir.core.config import COMMAND_TIMEOUT, SAFE_COMMAND_PREFIXES, SHELL_META


class ExecutionRunner:
    """Выполняет проверочные команды с белым списком и поддержкой стриминга."""

    @staticmethod
    def is_trusted(cmd: str, extra_prefixes: Optional[Iterable[str]] = None) -> bool:
        if SHELL_META.search(cmd):
            return False
        prefixes = set(SAFE_COMMAND_PREFIXES)
        if extra_prefixes:
            prefixes |= set(extra_prefixes)
        return any(cmd == p or cmd.startswith(p + ' ') for p in prefixes)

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
    ) -> Tuple[bool, str]:
        """Синхронный запуск команды с выводом хвоста (экономия токенов)."""
        cmd = command.strip()
        if not cmd:
            return False, "Empty command."

        allowed, reason = cls._authorize(
            cmd,
            extra_prefixes=extra_prefixes,
            auto_confirm=auto_confirm,
            confirm_fn=confirm_fn,
        )
        if not allowed:
            return False, reason

        start = datetime.now()
        try:
            res = subprocess.run(
                cmd,
                cwd=root,
                shell=True,
                capture_output=True,
                encoding='utf-8',
                errors='replace',
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return False, f"❌ TIMEOUT: Превышен лимит времени выполнения ({timeout}с)."
        except OSError as e:
            return False, f"❌ SYSTEM ERROR: {e}"

        duration = (datetime.now() - start).total_seconds()
        ok = res.returncode == 0
        status = "✅ SUCCESS" if ok else "❌ FAILED"
        summary = [
            f"{status} (Completed in {duration:.1f}s, Exit Code: {res.returncode})",
            "\n--- COMMAND OUTPUT (TAIL) ---",
        ]
        lines = [l for l in (res.stdout + "\n" + res.stderr).splitlines() if l.strip()]
        summary.extend(lines[-40:])
        return ok, "\n".join(summary)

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
    ) -> Tuple[bool, str]:
        """Запуск команды со стримингом строк вывода и защитой от зависания по таймауту."""
        cmd = command.strip()
        if not cmd:
            return False, "Empty command."

        allowed, reason = cls._authorize(
            cmd,
            extra_prefixes=extra_prefixes,
            auto_confirm=auto_confirm,
            confirm_fn=confirm_fn,
        )
        if not allowed:
            return False, reason

        start = datetime.now()
        collected: List[str] = []
        timed_out = threading.Event()
        proc: Optional[subprocess.Popen[str]] = None
        timer: Optional[threading.Timer] = None

        def _kill_on_timeout() -> None:
            timed_out.set()
            cls._terminate_process_tree(proc)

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
            timer = threading.Timer(timeout, _kill_on_timeout)
            timer.daemon = True
            timer.start()

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if timed_out.is_set():
                    break
                line = raw_line.rstrip('\r\n')
                if line:
                    collected.append(line)
                    if on_line is not None:
                        on_line(line)
            proc.wait(timeout=max(1, timeout))
            returncode = proc.returncode
        except subprocess.TimeoutExpired:
            cls._terminate_process_tree(proc)
            return False, f"❌ TIMEOUT: Превышен лимит времени выполнения ({timeout}с)."
        except OSError as e:
            return False, f"❌ SYSTEM ERROR: {e}"
        finally:
            if timer is not None:
                timer.cancel()
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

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
