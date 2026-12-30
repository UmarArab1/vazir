"""Самообновляемая память проекта (.ai/NOTES.md)."""

from datetime import datetime
from pathlib import Path
from typing import Tuple

from vazir.core.config import AI_DIR_NAME, MAX_NOTES_BYTES
from vazir.tools.fs import read_text, write_text


def notes_path(root: Path) -> Path:
    return root / AI_DIR_NAME / "NOTES.md"


def load_notes(root: Path) -> str:
    p = notes_path(root)
    if not p.is_file():
        return ""
    try:
        text, _ = read_text(p)
    except OSError:
        return ""
    text = text.strip()
    raw = text.encode('utf-8')
    if len(raw) > MAX_NOTES_BYTES:
        # Свежие заметки внизу файла: обрезаем начало по границе строки.
        tail = raw[-MAX_NOTES_BYTES:].decode('utf-8', errors='ignore')
        text = "… (старые заметки обрезаны)\n" + tail.split('\n', 1)[-1]
    return text


def notes_block(root: Path) -> str:
    text = load_notes(root)
    if not text:
        return ""
    sep = "-" * 80
    return "\n".join(["PROJECT NOTES (.ai/NOTES.md):", sep, text, sep, ""]) + "\n"


def add_note(root: Path, text: str) -> Tuple[bool, str]:
    text = " ".join(text.split())  # заметка = одна строка списка
    if not text:
        return False, "Пустая заметка."
    p = notes_path(root)
    if p.is_file():
        content, eol = read_text(p)
    else:
        content, eol = "# Заметки проекта\n\n", "\n"
    if content and not content.endswith('\n'):
        content += '\n'
    content += f"- [{datetime.now():%Y-%m-%d}] {text}\n"
    write_text(p, content, eol)
    return True, f"Заметка добавлена: {p.relative_to(root).as_posix()}"
