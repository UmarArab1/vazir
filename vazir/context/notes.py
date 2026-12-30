"""Самообновляемая память проекта (.ai/NOTES.md)."""

from datetime import datetime
from pathlib import Path
from typing import List, Tuple

from vazir.core.config import AI_DIR_NAME, MAX_NOTES_BYTES, REPO_RULE_FILES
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


def load_repo_rules(root: Path) -> List[Tuple[str, str]]:
    """Читает read-only правила репозитория (VAZIR.md / AGENTS.md) из корня проекта."""
    found: List[Tuple[str, str]] = []
    for filename in REPO_RULE_FILES:
        p = root / filename
        if not p.is_file():
            continue
        try:
            text, _ = read_text(p)
        except OSError:
            continue
        text = text.strip()
        if not text:
            continue
        raw = text.encode('utf-8')
        if len(raw) > MAX_NOTES_BYTES:
            head = raw[:MAX_NOTES_BYTES].decode('utf-8', errors='ignore')
            text = head.rsplit('\n', 1)[0] + "\n… (правила обрезаны по лимиту)"
        found.append((filename, text))
    return found


def repo_rules_block(root: Path) -> str:
    items = load_repo_rules(root)
    if not items:
        return ""
    sep = "-" * 80
    parts: List[str] = []
    for filename, text in items:
        parts.append("\n".join([f"REPOSITORY RULES ({filename}, read-only):", sep, text, sep]))
    return "\n\n".join(parts) + "\n"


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
