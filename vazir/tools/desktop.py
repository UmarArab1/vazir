"""Инструменты визуального контроля ПК (скриншоты, UI tree, мышь/клавиатура с fail-safe)."""

from __future__ import annotations

import base64
import ctypes
import io
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from vazir.core.config import AI_DIR_NAME
from vazir.core.security import log_system_action, resolve_inside


def _check_failsafe() -> Optional[str]:
    """Аварийная остановка: если курсор в левом верхнем углу экрана (0..4, 0..4), прерываем действие."""
    if os.name == "nt":
        try:
            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
            pt = _POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):  # type: ignore[attr-defined]
                if pt.x <= 4 and pt.y <= 4:
                    return "Fail-safe сработал: курсор в левом верхнем углу экрана (0, 0)."
        except (OSError, AttributeError):
            pass
    return None


def screen_capture(
    root: Path,
    *,
    save_path: str = "",
    access_level: str = "repo",
) -> Tuple[bool, str, Optional[str]]:
    """Делает снимок экрана в PNG. Возвращает (ok, сообщение_или_путь, base64_png)."""
    if access_level not in ("host-read", "full-control"):
        return False, "Снимок экрана требует /access host-read или /access full-control.", None

    if save_path:
        dest = resolve_inside(root, save_path)
        if dest is None:
            return False, f"Недопустимый путь сохранения скриншота: {save_path}", None
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        dest = root / AI_DIR_NAME / "screenshots" / f"screen_{stamp}.png"
    dest.parent.mkdir(parents=True, exist_ok=True)

    png_bytes: Optional[bytes] = None
    try:
        from PIL import ImageGrab  # type: ignore[import-not-found]
        img = ImageGrab.grab()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
    except Exception:
        pass

    if png_bytes is None:
        try:
            import mss  # type: ignore[import-not-found]
            import mss.tools  # type: ignore[import-not-found]
            with mss.mss() as sct:
                shot = sct.grab(sct.monitors[1])
                png_bytes = mss.tools.to_png(shot.rgb, shot.size)
        except Exception:
            pass

    if png_bytes is None:
        try:
            if sys.platform == "darwin" and shutil.which("screencapture"):
                subprocess.run(["screencapture", "-x", str(dest)], check=True, timeout=10)
                png_bytes = dest.read_bytes()
            elif os.name != "nt":
                for cmd in (["grim", str(dest)], ["scrot", str(dest)], ["import", "-window", "root", str(dest)]):
                    if shutil.which(cmd[0]):
                        subprocess.run(cmd, check=True, timeout=10)
                        png_bytes = dest.read_bytes()
                        break
            elif os.name == "nt":
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                    "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                    "$bmp = New-Object System.Drawing.Bitmap($b.Width, $b.Height); "
                    "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                    "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
                    f"$bmp.Save('{str(dest).replace(chr(39), chr(39)*2)}', [System.Drawing.Imaging.ImageFormat]::Png)"
                )
                subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, timeout=15)
                png_bytes = dest.read_bytes()
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Не удалось сделать снимок экрана: {e}", None

    if not png_bytes:
        return False, "Снимок экрана недоступен (установите pillow или mss).", None
    if not dest.is_file():
        dest.write_bytes(png_bytes)

    b64 = base64.b64encode(png_bytes).decode("ascii")
    rel = dest.relative_to(root).as_posix()
    log_system_action(root, "screen_capture", rel, access_level=access_level)
    return True, f"Скриншот сохранён: {rel} ({len(png_bytes)} B)", b64


def ui_tree(
    window_title: str = "",
    *,
    max_items: int = 80,
    access_level: str = "repo",
) -> Tuple[bool, str]:
    """Возвращает дерево доступных UI-элементов активного или указанного окна."""
    if access_level not in ("host-read", "full-control"):
        return False, "Инспектор UI-дерева требует /access host-read или /access full-control."
    if os.name == "nt":
        clean_title = window_title.replace("'", "''").strip()
        ps = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes; "
            "$root = [System.Windows.Automation.AutomationElement]::RootElement; "
            "$cond = [System.Windows.Automation.Condition]::TrueCondition; "
            "$wins = $root.FindAll([System.Windows.Automation.TreeScope]::Children, $cond); "
            f"$filter = '{clean_title}'.ToLower(); "
            "$out = @(); "
            "foreach ($w in $wins) { "
            "  $n = $w.Current.Name; if (-not $n) { continue }; "
            "  if ($filter -and -not $n.ToLower().Contains($filter)) { continue }; "
            "  $out += ('WINDOW: ' + $n); "
            "  if ($filter) { "
            "    $els = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond); "
            "    $i = 0; foreach ($e in $els) { "
            "      $en = $e.Current.Name; $et = $e.Current.ControlType.ProgrammaticName; "
            "      if ($en) { $out += ('  [' + $et + '] ' + $en); $i++ }; "
            f"      if ($i -ge {max(10, max_items)}) {{ break }} "
            "    }; break "
            "  } "
            "}; $out -join \"`n\""
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
            )
            return (res.returncode == 0), (res.stdout.strip() or "(окна не найдены)")
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Ошибка UI Automation: {e}"
    if sys.platform == "darwin":
        script = 'tell application "System Events" to get name of every process whose visible is true'
        try:
            res = subprocess.run(["osascript", "-e", script], capture_output=True, encoding="utf-8", timeout=8)
            return (res.returncode == 0), res.stdout.strip()
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"Ошибка Accessibility API: {e}"
    return False, "UI tree поддерживается через AT-SPI/pywinauto (установите опциональный пакет)."


def mouse_click(
    x: int,
    y: int,
    root: Path,
    *,
    button: str = "left",
    double: bool = False,
    access_level: str = "repo",
    auto_confirm: bool = False,
    confirm_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[bool, str]:
    if access_level != "full-control":
        return False, "Управление мышью доступно только в режиме /access full-control."
    fs = _check_failsafe()
    if fs:
        return False, fs
    desc = f"mouse_click({x}, {y}, button={button}, double={double})"
    if not auto_confirm and (confirm_fn is None or not confirm_fn(desc)):
        return False, "Действие мыши отменено пользователем."

    try:
        import pyautogui  # type: ignore[import-not-found]
        pyautogui.click(x=x, y=y, button=button, clicks=2 if double else 1)
        log_system_action(root, "mouse_click", desc, access_level=access_level)
        return True, f"Клик выполнен: ({x}, {y})"
    except ImportError:
        pass

    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32  # type: ignore[attr-defined]
            u32.SetCursorPos(int(x), int(y))
            down_flag, up_flag = (0x0008, 0x0010) if button == "right" else (0x0002, 0x0004)
            for _ in range(2 if double else 1):
                u32.mouse_event(down_flag, 0, 0, 0, 0)
                u32.mouse_event(up_flag, 0, 0, 0, 0)
            log_system_action(root, "mouse_click", desc, access_level=access_level)
            return True, f"Клик выполнен: ({x}, {y})"
        except (OSError, AttributeError) as e:
            return False, f"Ошибка WinAPI mouse_click: {e}"
    if shutil.which("xdotool"):
        btn_num = "3" if button == "right" else "1"
        subprocess.run(["xdotool", "mousemove", str(x), str(y), "click", "--repeat", "2" if double else "1", btn_num], check=False, timeout=5)
        log_system_action(root, "mouse_click", desc, access_level=access_level)
        return True, f"Клик выполнен: ({x}, {y})"
    return False, "Для mouse_click на этой ОС установите pyautogui или xdotool."


def key_type(
    text: str,
    root: Path,
    *,
    hotkey: Optional[List[str]] = None,
    access_level: str = "repo",
    auto_confirm: bool = False,
    confirm_fn: Optional[Callable[[str], bool]] = None,
) -> Tuple[bool, str]:
    if access_level != "full-control":
        return False, "Управление клавиатурой доступно только в режиме /access full-control."
    fs = _check_failsafe()
    if fs:
        return False, fs
    desc = f"hotkey={hotkey}" if hotkey else f"key_type({text[:40]!r})"
    if not auto_confirm and (confirm_fn is None or not confirm_fn(desc)):
        return False, "Ввод с клавиатуры отменён пользователем."
    try:
        import pyautogui  # type: ignore[import-not-found]
        if hotkey:
            pyautogui.hotkey(*hotkey)
        elif text:
            pyautogui.write(text, interval=0.01)
        log_system_action(root, "key_type", desc, access_level=access_level)
        return True, f"Выполнено: {desc}"
    except ImportError:
        pass
    if os.name != "nt" and shutil.which("xdotool"):
        if hotkey:
            subprocess.run(["xdotool", "key", "+".join(hotkey)], check=False, timeout=5)
        elif text:
            subprocess.run(["xdotool", "type", "--delay", "10", text], check=False, timeout=10)
        log_system_action(root, "key_type", desc, access_level=access_level)
        return True, f"Выполнено: {desc}"
    return False, "Для key_type установите опциональный пакет pyautogui (или xdotool на Linux)."
