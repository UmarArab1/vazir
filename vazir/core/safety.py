"""Движок чекпоинтов и откатов (основа для команд /rewind и /undo)."""

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from vazir.core.config import BACKUP_DIR_NAME, MAX_CHECKPOINTS
from vazir.core.security import resolve_inside


class SafetyManager:
    """Сохраняет снимки файлов перед изменениями и поддерживает пошаговый откат."""

    @staticmethod
    def _checkpoints(root: Path) -> List[Path]:
        bdir = root / BACKUP_DIR_NAME
        if not bdir.is_dir():
            return []
        return sorted(p for p in bdir.iterdir() if p.is_dir())

    @classmethod
    def list_checkpoints(cls, root: Path) -> List[Dict[str, Any]]:
        """Возвращает список доступных чекпоинтов от старых к новым."""
        result: List[Dict[str, Any]] = []
        for cp in cls._checkpoints(root):
            meta_file = cp / "meta.json"
            if not meta_file.is_file():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            result.append({
                "id": cp.name,
                "timestamp": meta.get("timestamp", cp.name),
                "label": meta.get("label", ""),
                "files": meta.get("files", []),
            })
        return result

    @staticmethod
    def _is_pinned(cp: Path) -> bool:
        meta_file = cp / "meta.json"
        if not meta_file.is_file():
            return False
        try:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
            return bool(meta.get("pinned", False))
        except (OSError, ValueError):
            return False

    @classmethod
    def pin_checkpoint(cls, root: Path, checkpoint_id: str) -> bool:
        """Защищает чекпоинт от автоматической ротации (используется для /undo задачи)."""
        meta_file = root / BACKUP_DIR_NAME / checkpoint_id / "meta.json"
        if not meta_file.is_file():
            return False
        try:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
            meta["pinned"] = True
            meta_file.write_text(json.dumps(meta, indent=2), encoding='utf-8')
            return True
        except (OSError, ValueError):
            return False

    @classmethod
    def add_file_to_checkpoint(cls, root: Path, checkpoint_id: str, file_path: Path) -> bool:
        """Добавляет исходное состояние файла в существующий чекпоинт, если его там ещё нет."""
        cp = root / BACKUP_DIR_NAME / checkpoint_id
        meta_file = cp / "meta.json"
        if not meta_file.is_file():
            return False
        try:
            rel = file_path.resolve().relative_to(root.resolve()).as_posix()
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
            entries = meta.get("files", [])
            if any(item.get("path") == rel for item in entries):
                return True
            if file_path.is_file():
                dest = cp / "files" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file_path, dest)
                entries.append({"path": rel, "action": "restore"})
            else:
                entries.append({"path": rel, "action": "delete_on_rollback"})
            meta["files"] = entries
            meta_file.write_text(json.dumps(meta, indent=2), encoding='utf-8')
            return True
        except (OSError, ValueError):
            return False

    @classmethod
    def create_checkpoint(
        cls,
        root: Path,
        files: List[Path],
        *,
        label: str = "",
        max_checkpoints: int = MAX_CHECKPOINTS,
        pinned: bool = False,
    ) -> str:
        bdir = root / BACKUP_DIR_NAME
        base_stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        stamp = base_stamp
        suffix = 1
        while (bdir / stamp).exists():
            stamp = f"{base_stamp}_{suffix}"
            suffix += 1
        cp = bdir / stamp
        # Копии лежат в files/, иначе файл проекта meta.json затёр бы метаданные.
        (cp / "files").mkdir(parents=True, exist_ok=True)

        entries: List[Dict[str, str]] = []
        for f in dict.fromkeys(files):
            rel = f.relative_to(root).as_posix()
            if f.is_file():
                dest = cp / "files" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
                entries.append({"path": rel, "action": "restore"})
            else:
                entries.append({"path": rel, "action": "delete_on_rollback"})

        payload: Dict[str, Any] = {"timestamp": stamp, "files": entries}
        if label:
            payload["label"] = label
        if pinned:
            payload["pinned"] = True
        (cp / "meta.json").write_text(json.dumps(payload, indent=2), encoding='utf-8')

        limit = max(1, max_checkpoints)
        unpinned = [old for old in cls._checkpoints(root) if not cls._is_pinned(old)]
        for old in unpinned[:-limit]:
            shutil.rmtree(old, ignore_errors=True)
        return stamp

    @classmethod
    def _restore_checkpoint(cls, root: Path, cp: Path) -> Tuple[bool, List[str]]:
        meta_file = cp / "meta.json"
        if not meta_file.is_file():
            return False, [f"Метаданные чекпоинта [{cp.name}] не найдены."]

        try:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            return False, [f"Ошибка чтения метаданных [{cp.name}]: {e}"]

        logs = [f"Откат изменений к состоянию [{cp.name}]..."]
        for item in meta.get("files", []):
            rel = str(item.get("path", ""))
            target = resolve_inside(root, rel)
            if target is None:
                logs.append(f"Пропущен небезопасный путь в чекпоинте: {rel}")
                continue
            if item.get("action") == "restore":
                src = cp / "files" / rel
                if not src.is_file():
                    src = cp / rel  # совместимость со старыми чекпоинтами
                if src.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target)
                    logs.append(f"Восстановлен: {rel}")
            elif target.is_file():
                target.unlink()
                logs.append(f"Удален созданный файл: {rel}")
        return True, logs

    @classmethod
    def rollback(cls, root: Path) -> Tuple[bool, str]:
        """Откатывает последний чекпоинт и удаляет его из стека."""
        checkpoints = cls._checkpoints(root)
        if not checkpoints:
            return False, "Нет доступных чекпоинтов для отката."

        cp = checkpoints[-1]
        ok, logs = cls._restore_checkpoint(root, cp)
        if not ok:
            return False, "\n".join(logs)

        # Использованный чекпоинт удаляем: повторный rollback идёт на шаг глубже.
        shutil.rmtree(cp, ignore_errors=True)
        remaining = len(cls._checkpoints(root))
        logs.append(f"Откат завершен! Доступно ещё откатов: {remaining}")
        return True, "\n".join(logs)

    @classmethod
    def rewind_to(cls, root: Path, checkpoint_id: str) -> Tuple[bool, str]:
        """Откатывает проект к указанному чекпоинту (включительно, от новых к старым)."""
        checkpoints = cls._checkpoints(root)
        idx = next((i for i, cp in enumerate(checkpoints) if cp.name == checkpoint_id), None)
        if idx is None:
            return False, f"Чекпоинт [{checkpoint_id}] не найден."

        all_logs: List[str] = []
        for cp in reversed(checkpoints[idx:]):
            ok, logs = cls._restore_checkpoint(root, cp)
            all_logs.extend(logs)
            if not ok:
                return False, "\n".join(all_logs)
            shutil.rmtree(cp, ignore_errors=True)

        remaining = len(cls._checkpoints(root))
        all_logs.append(f"Rewind к [{checkpoint_id}] завершен! Доступно ещё откатов: {remaining}")
        return True, "\n".join(all_logs)

    @classmethod
    def restore_file(
        cls,
        root: Path,
        rel_path: str,
        checkpoint_id: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Восстанавливает один файл из указанного или последнего содержащего его чекпоинта."""
        target = resolve_inside(root, rel_path)
        if target is None:
            return False, f"Небезопасный или недопустимый путь: {rel_path}"
        rel = target.relative_to(root.resolve()).as_posix()

        checkpoints = cls._checkpoints(root)
        if checkpoint_id is not None:
            cp = next((c for c in checkpoints if c.name == checkpoint_id), None)
            if cp is None:
                return False, f"Чекпоинт [{checkpoint_id}] не найден."
            candidates = [cp]
        else:
            if not checkpoints:
                return False, "Нет доступных чекпоинтов для восстановления."
            candidates = list(reversed(checkpoints))

        for cp in candidates:
            meta_file = cp / "meta.json"
            if not meta_file.is_file():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            for item in meta.get("files", []):
                if str(item.get("path", "")) != rel:
                    continue
                if item.get("action") == "restore":
                    src = cp / "files" / rel
                    if not src.is_file():
                        src = cp / rel
                    if not src.is_file():
                        return False, f"Резервная копия '{rel}' в чекпоинте [{cp.name}] не найдена."
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, target)
                    return True, f"Файл '{rel}' восстановлен из чекпоинта [{cp.name}]."
                if target.is_file():
                    target.unlink()
                    return True, f"Созданный файл '{rel}' удалён по чекпоинту [{cp.name}]."
                return True, f"Файл '{rel}' уже отсутствует (чекпоинт [{cp.name}])."

        if checkpoint_id is not None:
            return False, f"Файл '{rel}' не найден в чекпоинте [{checkpoint_id}]."
        return False, f"Файл '{rel}' не найден ни в одном чекпоинте."
