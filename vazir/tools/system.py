"""Системные инструменты ОС и фоновые процессы (stdlib без тяжёлых зависимостей)."""

from __future__ import annotations

import ctypes
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, Optional, Tuple

from vazir.core.security import log_system_action, resolve_host_path
from vazir.tools.runner import ExecutionRunner

_SERVICE_NAME_RE = re.compile(r'^[A-Za-z0-9_.@-]+$')


@dataclass
class _BgTask:
    id: str
    command: str
    proc: subprocess.Popen[str]
    started_at: float
    lines: Deque[str] = field(default_factory=lambda: deque(maxlen=400))
    lock: threading.Lock = field(default_factory=threading.Lock)


class BackgroundTaskManager:
    """Управляет фоновыми процессами (dev-серверы, воркеры) с автоматической очисткой."""

    def __init__(self) -> None:
        self._tasks: Dict[str, _BgTask] = {}
        self._counter = 0
        self._lock = threading.Lock()

    def start_background(
        self,
        command: str,
        root: Path,
        *,
        extra_prefixes: Optional[Iterable[str]] = None,
        denied_patterns: Optional[Iterable[str]] = None,
        auto_confirm: bool = False,
        confirm_fn: Optional[Callable[[str], bool]] = None,
        access_level: str = "repo",
    ) -> Tuple[bool, str]:
        cmd = command.strip()
        if not cmd:
            return False, "Пустая команда."
        denied = ExecutionRunner.is_denied(cmd, denied_patterns)
        if denied is not None:
            return False, f"Execution denied: dangerous command pattern '{denied}'."
        allowed, reason, trusted = ExecutionRunner._authorize(
            cmd,
            extra_prefixes=extra_prefixes,
            auto_confirm=auto_confirm,
            confirm_fn=confirm_fn,
        )
        if not allowed:
            return False, reason

        popen_target, use_shell = ExecutionRunner._prepare_exec(cmd, trusted=trusted)
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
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
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **popen_kwargs,
            )
        except OSError as e:
            return False, f"Не удалось запустить фоновую задачу: {e}"

        with self._lock:
            self._counter += 1
            tid = f"bg_{self._counter}"
            task = _BgTask(id=tid, command=cmd, proc=proc, started_at=time.monotonic())
            self._tasks[tid] = task

        def _reader() -> None:
            assert proc.stdout is not None
            try:
                for raw_ln in proc.stdout:
                    ln = raw_ln.rstrip("\r\n")
                    if ln:
                        with task.lock:
                            task.lines.append(ln)
            except OSError:
                pass
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        threading.Thread(target=_reader, daemon=True).start()
        log_system_action(root, "start_background", f"{tid}: {cmd}", access_level=access_level)
        return True, f"Фоновая задача запущена: id={tid}, pid={proc.pid}, cmd={cmd}"

    def task_output(self, task_id: str, *, tail: int = 80) -> Tuple[bool, str]:
        with self._lock:
            task = self._tasks.get(task_id.strip())
        if task is None:
            known = ", ".join(sorted(self._tasks)) or "(нет задач)"
            return False, f"Задача '{task_id}' не найдена. Активные/недавние: {known}"
        rc = task.proc.poll()
        status = "running" if rc is None else f"exited ({rc})"
        elapsed = time.monotonic() - task.started_at
        with task.lock:
            lines = list(task.lines)[-max(1, min(400, tail)):]
        header = f"[{task.id}] {status} · pid={task.proc.pid} · {elapsed:.1f}s · {task.command}"
        return True, header + ("\n" + "\n".join(lines) if lines else "\n(вывода пока нет)")

    def stop_task(self, task_id: str, root: Optional[Path] = None, *, access_level: str = "repo") -> Tuple[bool, str]:
        with self._lock:
            task = self._tasks.get(task_id.strip())
        if task is None:
            return False, f"Задача '{task_id}' не найдена."
        if task.proc.poll() is None:
            ExecutionRunner._terminate_process_tree(task.proc)
            try:
                task.proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if root is not None:
            log_system_action(root, "stop_task", f"{task.id}: {task.command}", access_level=access_level)
        return True, f"Задача {task.id} остановлена (exit={task.proc.returncode})."

    def list_tasks(self) -> list[Dict[str, Any]]:
        """Возвращает снимок активных и завершённых фоновых задач."""
        with self._lock:
            tasks = list(self._tasks.values())
        now = time.monotonic()
        items: list[Dict[str, Any]] = []
        for task in tasks:
            rc = task.proc.poll()
            with task.lock:
                tail = list(task.lines)[-10:]
            items.append({
                "id": task.id,
                "command": task.command,
                "pid": task.proc.pid,
                "status": "running" if rc is None else f"exited ({rc})",
                "running": rc is None,
                "returncode": rc,
                "uptime_sec": round(max(0.0, now - task.started_at), 1),
                "tail": tail,
            })
        return items

    def stop_all(self) -> None:
        with self._lock:
            tasks = list(self._tasks.values())
        for t in tasks:
            if t.proc.poll() is None:
                ExecutionRunner._terminate_process_tree(t.proc)


def _memory_summary() -> str:
    try:
        if os.name == "nt":
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                tot_gb = stat.ullTotalPhys / (1024 ** 3)
                avail_gb = stat.ullAvailPhys / (1024 ** 3)
                return f"{avail_gb:.1f} GB free / {tot_gb:.1f} GB total ({stat.dwMemoryLoad}% used)"
        elif Path("/proc/meminfo").is_file():
            info = {}
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    info[k.strip()] = int(v.strip().split()[0])
            tot = info.get("MemTotal", 0) / (1024 ** 2)
            avail = info.get("MemAvailable", info.get("MemFree", 0)) / (1024 ** 2)
            if tot > 0:
                return f"{avail:.1f} GB free / {tot:.1f} GB total"
    except (OSError, ValueError, AttributeError):
        pass
    return "недоступно"


def system_info(root: Path) -> Tuple[bool, str]:
    """Возвращает сводку об ОС, ресурсах, тулчейнах и именах переменных окружения (без значений!)."""
    disk = shutil.disk_usage(root)
    toolchains = [
        tool for tool in ("git", "python", "node", "npm", "go", "rustc", "cargo", "docker", "gh", "ssh")
        if shutil.which(tool)
    ]
    env_names = sorted(os.environ.keys())
    lines = [
        f"OS: {platform.system()} {platform.release()} ({platform.machine()})",
        f"Hostname: {platform.node()}",
        f"Python: {sys.version.split()[0]} ({sys.executable})",
        f"CPU cores: {os.cpu_count() or '?'}",
        f"RAM: {_memory_summary()}",
        f"Disk ({root}): {disk.free / (1024 ** 3):.1f} GB free / {disk.total / (1024 ** 3):.1f} GB total",
        f"Toolchains: {', '.join(toolchains) or 'none'}",
        f"Env vars (names only, {len(env_names)}): {', '.join(env_names[:60])}"
        + (" ..." if len(env_names) > 60 else ""),
    ]
    return True, "\n".join(lines)


_WIN_CMD_ENC = "oem" if os.name == "nt" else "utf-8"
_PS_UTF8 = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; "


def process_list(filter_str: str = "", *, limit: int = 40) -> Tuple[bool, str]:
    """Возвращает список запущенных процессов ОС."""
    filt = filter_str.strip().lower()
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                encoding=_WIN_CMD_ENC,
                errors="replace",
                timeout=10,
            )
        else:
            res = subprocess.run(
                ["ps", "-eo", "pid,pcpu,pmem,comm,args"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Не удалось получить список процессов: {e}"

    if res.returncode != 0:
        return False, (res.stderr or res.stdout or "Ошибка получения процессов").strip()
    rows = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    if filt:
        rows = [ln for ln in rows if filt in ln.lower()]
    if not rows:
        return True, f"Процессы по фильтру '{filter_str}' не найдены."
    shown = rows[:max(1, limit)]
    out = "\n".join(shown)
    if len(rows) > len(shown):
        out += f"\n... (показаны {len(shown)} из {len(rows)})"
    return True, out


def process_kill(
    pid: int,
    root: Path,
    *,
    access_level: str = "repo",
    auto_confirm: bool = False,
    confirm_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[bool, str]:
    if access_level != "full-control":
        return False, "Управление процессами доступно только в режиме /access full-control."
    if pid <= 4 or pid == os.getpid():
        return False, f"Запрещено завершать критический/текущий процесс PID={pid}."
    cmd_desc = f"kill process PID={pid}"
    if not auto_confirm:
        if confirm_fn is None or not confirm_fn(cmd_desc):
            return False, "Завершение процесса отменено пользователем."
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if res.returncode != 0:
                return False, (res.stderr or res.stdout or f"PID {pid} не завершён").strip()
        else:
            os.kill(pid, 15)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Ошибка завершения PID={pid}: {e}"
    log_system_action(root, "process_kill", f"PID={pid}", access_level=access_level)
    return True, f"Процесс PID={pid} завершён."


def service_control(
    name: str,
    action: str,
    root: Path,
    *,
    access_level: str = "repo",
    auto_confirm: bool = False,
    confirm_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[bool, str]:
    svc = name.strip()
    act = action.strip().lower()
    if not svc or not _SERVICE_NAME_RE.match(svc):
        return False, f"Некорректное имя службы: '{name}'"
    if act not in ("status", "start", "stop", "restart"):
        return False, "Допустимые действия: status, start, stop, restart."
    if act == "status":
        if access_level not in ("host-read", "full-control"):
            return False, "Проверка служб требует минимум /access host-read."
    else:
        if access_level != "full-control":
            return False, "Изменение состояния служб требует /access full-control."
        if not auto_confirm:
            if confirm_fn is None or not confirm_fn(f"service {act} {svc}"):
                return False, "Управление службой отменено пользователем."

    try:
        if os.name == "nt":
            if act == "status":
                cmd = ["sc", "query", svc]
            elif act == "start":
                cmd = ["sc", "start", svc]
            elif act == "stop":
                cmd = ["sc", "stop", svc]
            else:
                subprocess.run(["sc", "stop", svc], capture_output=True, timeout=15)
                cmd = ["sc", "start", svc]
        elif sys.platform == "darwin":
            cmd = ["launchctl", "list", svc] if act == "status" else ["launchctl", act, svc]
        else:
            cmd = ["systemctl", act, svc]
        res = subprocess.run(cmd, capture_output=True, encoding=_WIN_CMD_ENC, errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Ошибка управления службой {svc}: {e}"
    log_system_action(root, "service_control", f"{act} {svc}", access_level=access_level)
    out = (res.stdout or res.stderr or "").strip()
    return (res.returncode == 0), (out or f"service {act} {svc}: code {res.returncode}")


def clipboard_read() -> Tuple[bool, str]:
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", _PS_UTF8 + "Get-Clipboard"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            return (res.returncode == 0), res.stdout.rstrip("\r\n")
        if sys.platform == "darwin":
            res = subprocess.run(["pbpaste"], capture_output=True, encoding="utf-8", errors="replace", timeout=5)
            return (res.returncode == 0), res.stdout
        for tool in (["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]):
            if shutil.which(tool[0]):
                res = subprocess.run(tool, capture_output=True, encoding="utf-8", errors="replace", timeout=5)
                return (res.returncode == 0), res.stdout
        return False, "Не найдена утилита буфера обмена (wl-paste/xclip/xsel)."
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Ошибка чтения буфера обмена: {e}"


def clipboard_write(text: str) -> Tuple[bool, str]:
    try:
        if os.name == "nt":
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", _PS_UTF8 + "$input | Set-Clipboard"],
                input=text,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            return (res.returncode == 0), ("Скопировано в буфер обмена." if res.returncode == 0 else res.stderr.strip())
        if sys.platform == "darwin":
            res = subprocess.run(["pbcopy"], input=text, capture_output=True, encoding="utf-8", errors="replace", timeout=5)
            return (res.returncode == 0), "Скопировано в буфер обмена."
        for tool in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
            if shutil.which(tool[0]):
                res = subprocess.run(tool, input=text, capture_output=True, encoding="utf-8", errors="replace", timeout=5)
                return (res.returncode == 0), "Скопировано в буфер обмена."
        return False, "Не найдена утилита буфера обмена (wl-copy/xclip/xsel)."
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Ошибка записи в буфер обмена: {e}"


def open_target(
    target: str,
    root: Path,
    *,
    access_level: str = "repo",
    auto_confirm: bool = False,
    confirm_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[bool, str]:
    raw = target.strip()
    if not raw:
        return False, "Пустая цель."
    is_url = raw.startswith(("http://", "https://"))
    resolved: Optional[Path] = None
    if not is_url:
        resolved = resolve_host_path(root, raw, access_level=access_level)
        if resolved is None or not resolved.exists():
            return False, f"Путь недоступен или не найден: {raw}"
    if is_url or access_level != "repo":
        if not auto_confirm:
            if confirm_fn is None or not confirm_fn(f"open_target: {raw}"):
                return False, "Открытие отменено пользователем."
    try:
        if os.name == "nt":
            os.startfile(raw if is_url else str(resolved))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", raw if is_url else str(resolved)])
        else:
            subprocess.Popen(["xdg-open", raw if is_url else str(resolved)])
    except OSError as e:
        return False, f"Не удалось открыть {raw}: {e}"
    log_system_action(root, "open_target", raw, access_level=access_level)
    return True, f"Открыто: {raw}"


def desktop_notify(title: str, message: str) -> Tuple[bool, str]:
    clean_t = title.replace('"', "'").replace("\n", " ")[:80]
    clean_m = message.replace('"', "'").replace("\n", " ")[:200]
    try:
        if sys.platform == "darwin":
            subprocess.run(
                ["osascript", "-e", f'display notification "{clean_m}" with title "{clean_t}"'],
                capture_output=True,
                timeout=5,
            )
            return True, "Уведомление отправлено."
        if os.name != "nt" and shutil.which("notify-send"):
            subprocess.run(["notify-send", clean_t, clean_m], capture_output=True, timeout=5)
            return True, "Уведомление отправлено."
        if os.name == "nt":
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                "$n.Visible = $true; "
                f"$n.ShowBalloonTip(3000, '{clean_t}', '{clean_m}', [System.Windows.Forms.ToolTipIcon]::Info)"
            )
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, "Уведомление отправлено."
    except (OSError, subprocess.SubprocessError):
        pass
    sys.stdout.write("\a")
    sys.stdout.flush()
    return True, "Отправлен звуковой сигнал терминала."
