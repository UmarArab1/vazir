"""Проверка обновлений и самообновление vazir из GitHub Releases."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from vazir import __version__
from vazir.core.config import user_config_dir

GITHUB_REPO = "UmarArab1/vazir"
_RELEASES_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
_CHECK_TTL_SEC = 86_400


def _parse_semver(tag: str) -> Tuple[int, int, int]:
    clean = tag.strip().lstrip("vV").split("-", 1)[0]
    parts = clean.split(".")
    nums = []
    for p in parts[:3]:
        try:
            nums.append(int(p))
        except ValueError:
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def is_newer_version(latest: str, current: str = __version__) -> bool:
    return _parse_semver(latest) > _parse_semver(current)


def _platform_asset_name() -> Optional[str]:
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    if sys_name == "windows":
        return "vazir-windows-x64.zip"
    if sys_name == "linux":
        return "vazir-linux-x64.tar.gz"
    if sys_name == "darwin":
        if arch in ("arm64", "aarch64"):
            return "vazir-macos-arm64.tar.gz"
        return "vazir-macos-x64.tar.gz"
    return None


def fetch_latest_release(*, timeout: float = 5.0) -> Tuple[Optional[Dict[str, Any]], str]:
    req = urllib.request.Request(
        _RELEASES_API,
        headers={"User-Agent": f"vazir/{__version__}", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return (data if isinstance(data, dict) else None), ""
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as e:
        return None, f"Не удалось проверить обновления: {e}"


def check_update_cached(*, force: bool = False) -> Optional[str]:
    """Возвращает строку-уведомление, если доступна новая версия (кэш на 24 часа)."""
    cache_path = user_config_dir() / "update_check.json"
    now = time.time()
    latest_tag = ""
    if not force and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if now - float(cached.get("checked_at", 0)) < _CHECK_TTL_SEC:
                latest_tag = str(cached.get("latest", ""))
                if latest_tag and is_newer_version(latest_tag, __version__):
                    return f"Доступна новая версия {latest_tag} (у вас v{__version__}). Обновить: vazir update"
                return None
        except (OSError, ValueError):
            pass

    data, _ = fetch_latest_release(timeout=2.5)
    if not data:
        return None
    latest_tag = str(data.get("tag_name", "")).strip()
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({"checked_at": now, "latest": latest_tag}),
            encoding="utf-8",
        )
    except OSError:
        pass
    if latest_tag and is_newer_version(latest_tag, __version__):
        return f"Доступна новая версия {latest_tag} (у вас v{__version__}). Обновить: vazir update"
    return None


def _verify_sha256(file_path: Path, checksums_text: str, asset_name: str) -> bool:
    expected = ""
    for ln in checksums_text.splitlines():
        parts = ln.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*").endswith(asset_name):
            expected = parts[0].lower()
            break
    if not expected:
        return False
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower() == expected


def perform_self_update() -> Tuple[bool, str]:
    """Скачивает и устанавливает последнюю релизную сборку (или подсказывает команду для pip/git)."""
    # Удаляем остаток предыдущего .old бинарника на Windows
    if getattr(sys, "frozen", False):
        old_exe = Path(sys.executable).with_suffix(Path(sys.executable).suffix + ".old")
        old_exe.unlink(missing_ok=True)

    data, err = fetch_latest_release(timeout=10.0)
    if not data:
        return False, err
    latest = str(data.get("tag_name", "")).strip()
    if not latest:
        return False, "В ответе GitHub Releases нет tag_name."
    if not is_newer_version(latest, __version__):
        return True, f"У вас уже установлена последняя версия (v{__version__})."

    if not getattr(sys, "frozen", False):
        return True, (
            f"Доступна версия {latest} (у вас v{__version__}).\n"
            "Запуск из исходников/Python — обновите командой:\n"
            "  git pull  (или: pip install -U \"vazir[cli]\")\n"
            "Либо установите standalone-версию:\n"
            "  Windows: irm https://raw.githubusercontent.com/UmarArab1/vazir/main/install.ps1 | iex\n"
            "  Linux/macOS: curl -fsSL https://raw.githubusercontent.com/UmarArab1/vazir/main/install.sh | sh"
        )

    asset_name = _platform_asset_name()
    if not asset_name:
        return False, f"Неподдерживаемая платформа: {platform.system()} {platform.machine()}"

    assets = {str(a.get("name", "")): str(a.get("browser_download_url", "")) for a in (data.get("assets") or [])}
    dl_url = assets.get(asset_name)
    sum_url = assets.get("SHA256SUMS.txt")
    if not dl_url:
        return False, f"В релизе {latest} не найден файл {asset_name}."

    exe_dir = Path(sys.executable).resolve().parent
    with tempfile.TemporaryDirectory(prefix="vazir_upd_") as tmp:
        tmp_dir = Path(tmp)
        archive_path = tmp_dir / asset_name
        try:
            urllib.request.urlretrieve(dl_url, archive_path)
            if sum_url:
                sums_path = tmp_dir / "SHA256SUMS.txt"
                urllib.request.urlretrieve(sum_url, sums_path)
                if not _verify_sha256(archive_path, sums_path.read_text(encoding="utf-8", errors="replace"), asset_name):
                    return False, "Ошибка проверки SHA-256 архива обновления!"
        except (urllib.error.URLError, OSError) as e:
            return False, f"Ошибка скачивания релиза {latest}: {e}"

        extract_dir = tmp_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        if asset_name.endswith(".zip"):
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(extract_dir)
        else:
            with tarfile.open(archive_path) as tf:
                tf.extractall(extract_dir)

        cand_dir = extract_dir / "vazir"
        src_root = cand_dir if cand_dir.is_dir() else extract_dir
        cur_exe = Path(sys.executable).resolve()
        if os.name == "nt":
            old_exe = cur_exe.with_suffix(cur_exe.suffix + ".old")
            old_exe.unlink(missing_ok=True)
            os.replace(cur_exe, old_exe)
        for item in src_root.iterdir():
            dst = exe_dir / item.name
            if item.is_dir():
                if dst.exists():
                    shutil.rmtree(dst, ignore_errors=True)
                shutil.copytree(item, dst)
            else:
                shutil.copy2(item, dst)

    return True, f"vazir обновлён до версии {latest}! Перезапустите команду."


def _remove_windows_user_path(target_dir: Path) -> bool:
    if os.name != "nt":
        return False
    norm = str(target_dir.resolve()).rstrip("\\/").lower()
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                raw_val, reg_type = winreg.QueryValueEx(key, "Path")
            except FileNotFoundError:
                return False
            parts = [p for p in str(raw_val).split(";") if p.strip()]
            filtered = [p for p in parts if p.strip().rstrip("\\/").lower() != norm]
            if len(filtered) == len(parts):
                return False
            winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(filtered))
            return True
    except OSError:
        return False


def perform_uninstall(
    *,
    purge_config: bool = False,
    yes: bool = False,
    confirm_fn: Optional[Any] = None,
) -> Tuple[bool, str]:
    """Удаляет установленный Vazir CLI (standalone-бинарник или pip-пакет) и опционально конфиги."""
    frozen = bool(getattr(sys, "frozen", False))
    cfg_dir = user_config_dir()
    data_dir = Path.home() / ".vazir"
    win_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "vazir" if os.name == "nt" else None
    posix_dir = Path(os.environ.get("VAZIR_INSTALL_DIR") or (Path.home() / ".local" / "share" / "vazir"))
    posix_bin = Path(os.environ.get("VAZIR_BIN_DIR") or (Path.home() / ".local" / "bin")) / "vazir"

    summary_parts = []
    if frozen:
        install_dir = Path(sys.executable).resolve().parent
        summary_parts.append(f"бинарник в {install_dir}")
    elif os.name != "nt" and (posix_dir.exists() or posix_bin.is_symlink() or posix_bin.exists()):
        summary_parts.append(f"установка в {posix_dir}")
    elif win_dir is not None and win_dir.is_dir():
        summary_parts.append(f"установка в {win_dir}")
    else:
        summary_parts.append(f"Python-пакет vazir ({sys.executable})")
    if purge_config:
        summary_parts.append(f"конфиги ({cfg_dir}, {data_dir})")

    if not yes and confirm_fn is not None:
        if not confirm_fn(f"Удалить {', '.join(summary_parts)}?"):
            return False, "Удаление отменено пользователем."

    notes = []
    if purge_config:
        for d in (cfg_dir, data_dir):
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
                notes.append(f"Удалена папка настроек: {d}")

    if frozen:
        install_dir = Path(sys.executable).resolve().parent
        if os.name == "nt":
            _remove_windows_user_path(install_dir)
            cmd_str = f'ping -n 2 127.0.0.1 >nul & rmdir /s /q "{install_dir}"'
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(["cmd", "/c", cmd_str], creationflags=creation_flags)
            notes.append(f"Запланировано удаление {install_dir} и очистка User PATH.")
        else:
            if posix_bin.is_symlink() or posix_bin.is_file():
                posix_bin.unlink(missing_ok=True)
                notes.append(f"Удалена ссылка: {posix_bin}")
            shutil.rmtree(install_dir, ignore_errors=True)
            notes.append(f"Удалена директория: {install_dir}")
        return True, "\n".join(notes) or "Vazir CLI удалён."

    if os.name != "nt" and (posix_dir.exists() or posix_bin.is_symlink() or posix_bin.exists()):
        if posix_bin.is_symlink() or posix_bin.is_file():
            posix_bin.unlink(missing_ok=True)
            notes.append(f"Удалена ссылка: {posix_bin}")
        if posix_dir.exists():
            shutil.rmtree(posix_dir, ignore_errors=True)
            notes.append(f"Удалена директория: {posix_dir}")

    res = subprocess.run(
        [sys.executable, "-m", "pip", "uninstall", "-y", "vazir"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode == 0:
        notes.append("Пакет vazir удалён из текущего Python-окружения.")
        return True, "\n".join(notes)
    err_txt = (res.stderr or res.stdout or "").strip()
    if notes:
        return True, "\n".join(notes)
    return False, f"Не удалось выполнить pip uninstall: {err_txt or 'неизвестная ошибка'}"
