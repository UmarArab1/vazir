"""Операции с файлами: read_file, write_file, patch_file, delete_file, grep и unified diff."""

from __future__ import annotations

import ast
import difflib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from vazir.context.mapper import collect_files, match_glob
from vazir.core.config import DEFAULT_IGNORE_DIRS, MAX_CHECKPOINTS, MAX_TEXT_BYTES
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside


def read_text(path: Path, strict: bool = False) -> Tuple[str, str]:
    """Возвращает (текст с LF, исходный перевод строки), чтобы CRLF-файлы не превращались в LF."""
    with open(path, 'r', encoding='utf-8', errors='strict' if strict else 'replace', newline='') as f:
        raw = f.read()
    return raw.replace('\r\n', '\n'), '\r\n' if '\r\n' in raw else '\n'


def write_text(path: Path, text: str, eol: str = '\n') -> None:
    """Атомарная запись через временный файл в той же директории."""
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = text.replace('\r\n', '\n')
    data = normalized.replace('\n', eol) if eol != '\n' else normalized
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w',
            encoding='utf-8',
            newline='',
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".ai_tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(data)
        if path.exists():
            shutil.copymode(path, tmp_path)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def read_source(p: Path) -> str:
    """Читает исходник с проверкой размера и бинарности."""
    if p.stat().st_size > MAX_TEXT_BYTES:
        raise ValueError(f"файл больше {MAX_TEXT_BYTES // 1000} KB")
    data = p.read_bytes()
    if b'\0' in data[:8192]:
        raise ValueError("бинарный файл")
    return data.decode('utf-8', errors='replace').replace('\r\n', '\n')


def compute_diff(old_text: str, new_text: str, rel_path: str) -> str:
    """Строит unified diff для отображения в UI."""
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    return "".join(difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=f"a/{rel_path}",
        tofile=f"b/{rel_path}",
    ))


def read_file(
    root: Path,
    rel: str,
    start_line: int = 1,
    end_line: Optional[int] = None,
    *,
    max_lines: Optional[int] = None,
) -> Tuple[bool, str]:
    """Читает файл внутри проекта и возвращает содержимое с номерами строк."""
    target = resolve_inside(root, rel)
    if target is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
    if not target.is_file():
        return False, f"Файл не найден: {rel}"

    try:
        content = read_source(target)
    except (OSError, ValueError) as e:
        return False, f"Не удалось прочитать {rel}: {e}"

    lines = content.split('\n')
    total = len(lines)
    start = max(1, int(start_line))
    end = total if end_line is None else min(total, int(end_line))
    paged = False
    if end_line is None and max_lines is not None and max_lines > 0 and (end - start + 1) > max_lines:
        end = start + max_lines - 1
        paged = True
    if start > total:
        return False, f"start_line={start} выходит за пределы файла ({total} строк)."
    if end < start:
        return False, f"end_line={end} меньше start_line={start}."

    width = len(str(end))
    numbered = [f"{idx:>{width}} | {lines[idx - 1]}" for idx in range(start, end + 1)]
    header = f"# {target.relative_to(root).as_posix()} (lines {start}-{end} of {total})"
    out_lines = [header, *numbered]
    if paged:
        out_lines.append(
            f"# ... (показаны строки {start}-{end} из {total}; укажите start_line/end_line для продолжения)"
        )
    return True, "\n".join(out_lines)


def write_file(
    root: Path,
    rel: str,
    content: str,
    *,
    checkpoint: bool = True,
    max_checkpoints: int = MAX_CHECKPOINTS,
) -> Tuple[bool, str]:
    """Атомарно записывает файл внутри проекта с опциональным чекпоинтом."""
    target = resolve_inside(root, rel)
    if target is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
    if target.is_dir():
        return False, f"Путь является директорией: {rel}"

    try:
        if checkpoint:
            SafetyManager.create_checkpoint(
                root, [target], label=f"write {rel}", max_checkpoints=max_checkpoints
            )
        eol = '\n'
        if target.is_file():
            with open(target, 'rb') as f:
                if b'\r\n' in f.read(65536):
                    eol = '\r\n'
        write_text(target, content, eol)
    except OSError as e:
        return False, f"Ошибка записи {rel}: {e}"
    line_count = content.count('\n') + (1 if content and not content.endswith('\n') else 0)
    return True, f"Файл записан: {rel} ({line_count} строк)"


def delete_file(
    root: Path,
    rel: str,
    *,
    checkpoint: bool = True,
    max_checkpoints: int = MAX_CHECKPOINTS,
) -> Tuple[bool, str]:
    """Удаляет файл внутри проекта с сохранением чекпоинта для отката."""
    target = resolve_inside(root, rel)
    if target is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
    if not target.is_file():
        return False, f"Файл не найден: {rel}"
    try:
        if checkpoint:
            SafetyManager.create_checkpoint(
                root, [target], label=f"delete {rel}", max_checkpoints=max_checkpoints
            )
        target.unlink()
    except OSError as e:
        return False, f"Ошибка удаления {rel}: {e}"
    return True, f"Файл удален: {rel}"


def move_file(
    root: Path,
    src_rel: str,
    dst_rel: str,
    *,
    checkpoint: bool = True,
    max_checkpoints: int = MAX_CHECKPOINTS,
) -> Tuple[bool, str]:
    """Перемещает или переименовывает файл внутри проекта с единым чекпоинтом."""
    src = resolve_inside(root, src_rel)
    if src is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {src_rel}"
    dst = resolve_inside(root, dst_rel)
    if dst is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {dst_rel}"
    if not src.is_file():
        return False, f"Файл не найден: {src_rel}"

    src_posix = src.relative_to(root).as_posix()
    dst_posix = dst.relative_to(root).as_posix()
    if src_posix == dst_posix:
        return False, "Исходный и целевой пути совпадают."

    dst_exists = dst.exists() or dst.is_symlink()
    case_only_rename = False
    if dst_exists:
        try:
            case_only_rename = dst.exists() and os.path.samefile(src, dst)
        except OSError:
            case_only_rename = False
        if not case_only_rename:
            return False, f"Целевой путь уже существует: {dst_rel}"

    try:
        if checkpoint:
            SafetyManager.create_checkpoint(
                root,
                [src, dst],
                label=f"move {src_rel} -> {dst_rel}",
                max_checkpoints=max_checkpoints,
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        if case_only_rename:
            with tempfile.NamedTemporaryFile(
                dir=dst.parent, prefix=f".{dst.name}.", suffix=".mv_tmp", delete=False
            ) as tmp:
                tmp_path = Path(tmp.name)
            tmp_path.unlink(missing_ok=True)
            shutil.move(str(src), str(tmp_path))
            shutil.move(str(tmp_path), str(dst))
        else:
            shutil.move(str(src), str(dst))
    except OSError as e:
        return False, f"Ошибка перемещения {src_rel} -> {dst_rel}: {e}"
    return True, f"Файл перемещён: {src_rel} -> {dst_rel}"


def _indent_of(line: str) -> str:
    return line[:len(line) - len(line.lstrip())]


def _adapt_indent(line_indent: str, search_indent: str, file_indent: str) -> str:
    ref_indent = search_indent or line_indent
    same_style = (
        not (("\t" in file_indent and " " in file_indent) or ("\t" in ref_indent and " " in ref_indent))
        and (("\t" in file_indent) == ("\t" in ref_indent) or not file_indent or not ref_indent)
    )
    if same_style and (not file_indent or not ref_indent or ("\t" in file_indent) == ("\t" in ref_indent)):
        if line_indent.startswith(search_indent):
            return file_indent + line_indent[len(search_indent):]
        if search_indent.startswith(line_indent):
            dedent_len = min(len(file_indent), len(search_indent) - len(line_indent))
            return file_indent[:len(file_indent) - dedent_len]

    # Смешанные или отличающиеся стили отступов (табы vs пробелы): сдвиг по ширине.
    delta = len(line_indent.expandtabs(4)) - len(search_indent.expandtabs(4))
    use_tabs = "\t" in file_indent or (not file_indent and "\t" in line_indent)
    if delta > 0:
        step = "\t" * max(1, round(delta / 4)) if use_tabs else " " * delta
        return file_indent + step
    if delta < 0:
        if use_tabs:
            cut = min(len(file_indent), max(1, round((-delta) / 4)))
            return file_indent[:-cut] if cut else file_indent
        return file_indent[:max(0, len(file_indent) + delta)]
    return file_indent


def _snippet_around(text: str, start_line_0: int, span_lines: int, pad: int = 3) -> str:
    lines = text.split('\n')
    lo = max(0, start_line_0 - pad)
    hi = min(len(lines), start_line_0 + max(1, span_lines) + pad)
    width = len(str(hi))
    return "\n".join(f"{idx + 1:>{width}} | {lines[idx]}" for idx in range(lo, hi))


def _closest_snippet_hint(content: str, search: str, *, max_hits: int = 2) -> str:
    """Находит наиболее похожие фрагменты файла через difflib, чтобы агент поправил search за 1 шаг."""
    lines = content.split('\n')
    raw_search_lines = search.split('\n')
    non_empty_search = [(idx, l.strip()) for idx, l in enumerate(raw_search_lines) if l.strip()]
    if not lines or not non_empty_search:
        return ""
    needle = "\n".join(text for _, text in non_empty_search)
    win = max(1, len(raw_search_lines))
    if len(lines) > 400:
        anchor_offset, anchor_line = max(non_empty_search, key=lambda pair: len(pair[1]))
        scored_starts = sorted(
            (
                (difflib.SequenceMatcher(None, anchor_line, l.strip()).ratio(), max(0, i - anchor_offset))
                for i, l in enumerate(lines)
                if l.strip()
            ),
            reverse=True,
        )[:16]
        candidates = list(dict.fromkeys(start for _, start in scored_starts))
    else:
        candidates = list(range(max(1, len(lines) - win + 1)))

    scored: List[Tuple[float, int]] = []
    for i in candidates:
        chunk = "\n".join(l.strip() for l in lines[i:i + win])
        if not chunk:
            continue
        ratio = difflib.SequenceMatcher(None, needle, chunk).ratio()
        if ratio >= 0.42:
            scored.append((ratio, i))
    if not scored:
        return ""
    scored.sort(reverse=True)
    picked: List[Tuple[float, int]] = []
    for ratio, start in scored:
        if all(abs(start - prev) >= win for _, prev in picked):
            picked.append((ratio, start))
        if len(picked) >= max_hits:
            break
    parts = ["Ближайшие похожие фрагменты в файле:"]
    for ratio, start in picked:
        parts.append(f"(схожесть {ratio:.0%})\n{_snippet_around(content, start, win, pad=1)}")
    return "\n".join(parts)


def _match_line_numbers(text: str, needle: str, *, max_show: int = 10) -> str:
    lines_no: List[int] = []
    pos = 0
    step = max(1, len(needle))
    while len(lines_no) < max_show:
        idx = text.find(needle, pos)
        if idx == -1:
            break
        lines_no.append(text[:idx].count('\n') + 1)
        pos = idx + step
    return ", ".join(str(n) for n in lines_no)


def _patch_in_memory(content: str, search: str, replace: str) -> Tuple[bool, str, str, int, int]:
    raw_search = search.replace('\r\n', '\n')
    raw_replace = replace.replace('\r\n', '\n')
    if not raw_search.strip():
        return False, "Блок search пуст.", content, 0, 0

    raw_count = content.count(raw_search)
    if raw_count > 1:
        line_list = _match_line_numbers(content, raw_search)
        return False, (
            f"Блок search неоднозначен ({raw_count} точных совпадений на строках: {line_list}). "
            "Добавьте контекста."
        ), content, 0, 0
    if raw_count == 1:
        idx = content.index(raw_search)
        start_line = content[:idx].count('\n')
        new_content = content.replace(raw_search, raw_replace, 1)
        span = raw_replace.count('\n') + 1 if raw_replace else 0
        return True, "Патч успешно применен (exact match)", new_content, start_line, span

    search = raw_search.strip('\n')
    replace = raw_replace.strip('\n')

    count = content.count(search)
    if count > 1:
        line_list = _match_line_numbers(content, search)
        return False, (
            f"Блок search неоднозначен ({count} точных совпадений на строках: {line_list}). "
            "Добавьте контекста."
        ), content, 0, 0
    if count == 1:
        idx = content.index(search)
        start_line = content[:idx].count('\n')
        new_content = content.replace(search, replace, 1)
        span = replace.count('\n') + 1 if replace else 0
        return True, "Патч успешно применен (exact match)", new_content, start_line, span

    lines = content.split('\n')
    stripped = [l.strip() for l in lines]
    search_lines = search.split('\n')
    wanted = [l.strip() for l in search_lines]
    n = len(search_lines)

    hits = [i for i in range(len(lines) - n + 1) if stripped[i:i + n] == wanted]
    if len(hits) > 1:
        line_list = ", ".join(str(i + 1) for i in hits[:10])
        return False, (
            f"Неоднозначное совпадение: найдено {len(hits)} подходящих мест (строки: {line_list})."
        ), content, 0, 0
    matched_span = n
    if not hits:
        # Fallback: игнорируем разницу в пустых строках, если непустые trimmed-строки совпадают однозначно.
        wanted_ne = [w for w in wanted if w]
        if len(wanted_ne) >= 2:
            file_ne = [(idx, s) for idx, s in enumerate(stripped) if s]
            ne_hits: List[Tuple[int, int]] = []
            m = len(wanted_ne)
            for j in range(len(file_ne) - m + 1):
                if [file_ne[k][1] for k in range(j, j + m)] == wanted_ne:
                    ne_hits.append((file_ne[j][0], file_ne[j + m - 1][0]))
            if len(ne_hits) == 1:
                hits = [ne_hits[0][0]]
                matched_span = ne_hits[0][1] - ne_hits[0][0] + 1
    if not hits:
        hint = _closest_snippet_hint(content, search)
        base_msg = "Блок search не найден в файле. Возможно, реальный код отличается от предположений модели."
        return False, (f"{base_msg}\n\n{hint}" if hint else base_msg), content, 0, 0

    start = hits[0]
    if raw_replace == "":
        new_content = '\n'.join(lines[:start] + lines[start + matched_span:])
        return True, "Патч успешно применен (smart tabs/indent match)", new_content, start, 0

    anchor = next(i for i, l in enumerate(search_lines) if l.strip())
    anchor_text = search_lines[anchor].strip()
    file_anchor_idx = next(
        (idx for idx in range(start, start + matched_span) if lines[idx].strip() == anchor_text),
        start + min(anchor, matched_span - 1),
    )
    file_indent = _indent_of(lines[file_anchor_idx])
    search_indent = _indent_of(search_lines[anchor])

    adapted: List[str] = []
    for line in replace.split('\n'):
        if not line.strip():
            adapted.append("")
            continue
        adapted_indent = _adapt_indent(_indent_of(line), search_indent, file_indent)
        adapted.append(adapted_indent + line.lstrip())

    new_content = '\n'.join(lines[:start] + adapted + lines[start + matched_span:])
    return True, "Патч успешно применен (smart tabs/indent match)", new_content, start, len(adapted)


def apply_patch(
    target: Path,
    search: str,
    replace: str,
    *,
    _before_write: Optional[Callable[[], None]] = None,
) -> Tuple[bool, str]:
    """Применяет патч: сначала точное совпадение, затем умное сопоставление отступов."""
    if not target.is_file():
        return False, f"Файл не найден: {target.name}"
    if target.stat().st_size > MAX_TEXT_BYTES:
        return False, f"Файл больше {MAX_TEXT_BYTES // 1000} KB — патч пропущен."
    try:
        content, eol = read_text(target, strict=True)
    except UnicodeDecodeError:
        return False, "Файл не в UTF-8 — патч пропущен, чтобы не испортить кодировку."

    ok, msg, new_content, start_line, span = _patch_in_memory(content, search, replace)
    if not ok:
        return False, msg
    if _before_write is not None:
        _before_write()
    write_text(target, new_content, eol)
    snippet = _snippet_around(new_content, start_line, span)
    return True, f"{msg}\n{snippet}"


def apply_patches(
    target: Path,
    edits: List[Tuple[str, str]],
    *,
    _before_write: Optional[Callable[[], None]] = None,
) -> Tuple[bool, str]:
    """Атомарно применяет несколько последовательных правок к одному файлу."""
    if not edits:
        return False, "Список правок edits пуст."
    if not target.is_file():
        return False, f"Файл не найден: {target.name}"
    if target.stat().st_size > MAX_TEXT_BYTES:
        return False, f"Файл больше {MAX_TEXT_BYTES // 1000} KB — патч пропущен."
    try:
        content, eol = read_text(target, strict=True)
    except UnicodeDecodeError:
        return False, "Файл не в UTF-8 — патч пропущен, чтобы не испортить кодировку."

    cur = content
    reports: List[str] = []
    for idx, (search, replace) in enumerate(edits, 1):
        ok, msg, cur, start_line, span = _patch_in_memory(cur, search, replace)
        if not ok:
            return False, f"Правка #{idx}: {msg}"
        reports.append(f"[{idx}] {msg}\n{_snippet_around(cur, start_line, span)}")

    if _before_write is not None:
        _before_write()
    write_text(target, cur, eol)
    return True, f"Применено правок: {len(edits)}\n" + "\n---\n".join(reports)


def _edit_lines_in_memory(content: str, start_line: int, end_line: int, replace: str) -> Tuple[bool, str, str, int]:
    lines = content.split('\n')
    total = len(lines)
    if start_line < 1 or end_line < start_line or end_line > total:
        return False, f"Некорректный диапазон строк {start_line}-{end_line} (всего строк: {total}).", content, 0
    rep_norm = replace.replace('\r\n', '\n')
    if rep_norm == "":
        rep_lines: List[str] = []
    else:
        if rep_norm.endswith('\n'):
            rep_norm = rep_norm[:-1]
        rep_lines = rep_norm.split('\n')
    new_lines = lines[:start_line - 1] + rep_lines + lines[end_line:]
    return True, f"Патч по строкам {start_line}-{end_line} применён (line range)", '\n'.join(new_lines), max(1, len(rep_lines))


def edit_lines(
    target: Path,
    start_line: int,
    end_line: int,
    replace: str,
    *,
    _before_write: Optional[Callable[[], None]] = None,
) -> Tuple[bool, str]:
    """Заменяет диапазон строк [start_line..end_line] (1-based inclusive) в файле."""
    if not target.is_file():
        return False, f"Файл не найден: {target.name}"
    if target.stat().st_size > MAX_TEXT_BYTES:
        return False, f"Файл больше {MAX_TEXT_BYTES // 1000} KB — правка пропущена."
    try:
        content, eol = read_text(target, strict=True)
    except UnicodeDecodeError:
        return False, "Файл не в UTF-8 — правка пропущена, чтобы не испортить кодировку."

    ok, msg, new_content, span = _edit_lines_in_memory(content, start_line, end_line, replace)
    if not ok:
        return False, msg
    if _before_write is not None:
        _before_write()
    write_text(target, new_content, eol)
    snippet = _snippet_around(new_content, start_line - 1, span)
    return True, f"{msg}\n{snippet}"


def preview_patch(
    root: Path,
    rel: str,
    search: str = "",
    replace: str = "",
    *,
    edits: Optional[List[Tuple[str, str]]] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
) -> Tuple[bool, str, str]:
    """Строит diff будущего патча в памяти без записи на диск (для --confirm-edits)."""
    target = resolve_inside(root, rel)
    if target is None:
        return False, "", f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
    if not target.is_file():
        return False, "", f"Файл не найден: {rel}"
    if target.stat().st_size > MAX_TEXT_BYTES:
        return False, "", f"Файл больше {MAX_TEXT_BYTES // 1000} KB — предпросмотр пропущен."
    if (start_line is None) != (end_line is None):
        return False, "", "Укажите оба параметра: start_line и end_line."
    try:
        content, _ = read_text(target, strict=True)
    except (OSError, UnicodeDecodeError) as e:
        return False, "", str(e)

    cur = content
    if edits is not None:
        for idx, (s, r) in enumerate(edits, 1):
            ok, msg, cur, _, _ = _patch_in_memory(cur, s, r)
            if not ok:
                return False, "", f"Правка #{idx}: {msg}"
    elif start_line is not None and end_line is not None:
        ok, msg, cur, _ = _edit_lines_in_memory(cur, start_line, end_line, replace)
        if not ok:
            return False, "", msg
    else:
        ok, msg, cur, _, _ = _patch_in_memory(cur, search, replace)
        if not ok:
            return False, "", msg

    rel_posix = target.relative_to(root).as_posix()
    return True, compute_diff(content, cur, rel_posix), ""


def patch_file(
    root: Path,
    rel: str,
    search: str = "",
    replace: str = "",
    *,
    edits: Optional[List[Tuple[str, str]]] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    checkpoint: bool = True,
    max_checkpoints: int = MAX_CHECKPOINTS,
) -> Tuple[bool, str]:
    """Безопасная обёртка над apply_patch/apply_patches/edit_lines для агентного режима."""
    target = resolve_inside(root, rel)
    if target is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
    if (start_line is None) != (end_line is None):
        return False, "Укажите оба параметра: start_line и end_line."

    def _make_cp() -> None:
        if checkpoint and target.is_file():
            SafetyManager.create_checkpoint(
                root, [target], label=f"patch {rel}", max_checkpoints=max_checkpoints
            )

    if edits is not None:
        return apply_patches(target, edits, _before_write=_make_cp)
    if start_line is not None and end_line is not None:
        return edit_lines(target, start_line, end_line, replace, _before_write=_make_cp)
    return apply_patch(target, search, replace, _before_write=_make_cp)


def read_files(
    root: Path,
    items: List[Dict[str, Any]],
    *,
    max_lines_each: int = 400,
) -> Tuple[bool, str]:
    """Пакетно читает несколько файлов/диапазонов за один вызов."""
    if not isinstance(items, list) or not items:
        return False, "Список files пуст."
    blocks: List[str] = []
    any_ok = False
    for entry in items[:20]:
        if not isinstance(entry, dict):
            blocks.append("[Ошибка: ожидается объект {path, start_line?, end_line?}]")
            continue
        rel = str(entry.get("path", ""))
        try:
            s = int(entry["start_line"]) if entry.get("start_line") is not None else 1
            e = int(entry["end_line"]) if entry.get("end_line") is not None else None
        except (TypeError, ValueError):
            blocks.append(f"[{rel}: некорректные start_line/end_line]")
            continue
        ok, out = read_file(root, rel, s, e, max_lines=max_lines_each)
        if ok:
            any_ok = True
        blocks.append(out if ok else f"[Ошибка чтения {rel}]: {out}")
    if len(items) > 20:
        blocks.append(f"... (обработаны первые 20 из {len(items)} файлов)")
    return any_ok, "\n\n".join(blocks)


def _find_python_symbol(tree: ast.Module, symbol: str) -> Optional[ast.AST]:
    parts = [p.strip() for p in symbol.split(".") if p.strip()]
    if not parts:
        return None
    scope: List[ast.stmt] = tree.body
    node: Optional[ast.AST] = None
    for idx, name in enumerate(parts):
        found: Optional[ast.AST] = None
        for stmt in scope:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name == name:
                found = stmt
                break
        if found is None:
            return None
        node = found
        if idx < len(parts) - 1:
            if not isinstance(found, ast.ClassDef):
                return None
            scope = found.body
    return node


def find_python_symbol_span(source: str, symbol: str) -> Optional[Tuple[int, int]]:
    """Находит диапазон строк (1-based, inclusive) для top-level символа или Class.method."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    node = _find_python_symbol(tree, symbol)
    if node is None:
        return None
    start_ln = getattr(node, "lineno", None)
    end_ln = getattr(node, "end_lineno", None)
    if start_ln is None or end_ln is None:
        return None
    decs = getattr(node, "decorator_list", None) or []
    if decs:
        start_ln = min([start_ln] + [getattr(d, "lineno", start_ln) for d in decs])
    return (start_ln, end_ln)


def replace_symbol(
    root: Path,
    rel: str,
    symbol: str,
    replacement: str,
    *,
    checkpoint: bool = True,
    max_checkpoints: int = MAX_CHECKPOINTS,
) -> Tuple[bool, str]:
    """Заменяет Python-функцию, метод (Class.method) или класс по имени через AST."""
    target = resolve_inside(root, rel)
    if target is None:
        return False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}"
    if not target.is_file():
        return False, f"Файл не найден: {rel}"
    if target.suffix.lower() != ".py":
        return False, "replace_symbol поддерживает только Python-файлы (.py); для остальных используйте apply_patch."
    if target.stat().st_size > MAX_TEXT_BYTES:
        return False, f"Файл больше {MAX_TEXT_BYTES // 1000} KB — правка пропущена."
    try:
        content, eol = read_text(target, strict=True)
    except UnicodeDecodeError:
        return False, "Файл не в UTF-8 — правка пропущена."
    try:
        tree = ast.parse(content)
    except SyntaxError as e:
        return False, f"Не удалось распарсить {rel}: SyntaxError на строке {e.lineno}: {e.msg}"

    node = _find_python_symbol(tree, symbol)
    if node is None:
        return False, f"Символ '{symbol}' не найден в {rel}."
    decs = getattr(node, "decorator_list", None) or []
    start_ln = decs[0].lineno if decs else node.lineno  # type: ignore[attr-defined]
    end_ln = getattr(node, "end_lineno", start_ln) or start_ln
    lines = content.split("\n")
    target_indent = _indent_of(lines[start_ln - 1])

    rep_norm = replacement.replace("\r\n", "\n")
    if rep_norm == "":
        rep_lines: List[str] = []
    else:
        if rep_norm.endswith("\n"):
            rep_norm = rep_norm[:-1]
        rep_lines = rep_norm.split("\n")
        non_empty = [l for l in rep_lines if l.strip()]
        if target_indent and non_empty:
            first_ws = _indent_of(non_empty[0])
            style_mismatch = ("\t" in target_indent) != ("\t" in first_ws)
            if first_ws != target_indent and (
                not first_ws
                or len(first_ws.expandtabs(4)) < len(target_indent.expandtabs(4))
                or style_mismatch
            ):
                rep_lines = [
                    f"{_adapt_indent(_indent_of(l), first_ws, target_indent)}{l.lstrip()}" if l.strip() else ""
                    for l in rep_lines
                ]

    new_content = "\n".join(lines[:start_ln - 1] + rep_lines + lines[end_ln:])
    try:
        ast.parse(new_content)
    except SyntaxError as e:
        return False, f"После замены '{symbol}' возникает SyntaxError на строке {e.lineno}: {e.msg} — файл не изменён."

    if checkpoint:
        SafetyManager.create_checkpoint(
            root, [target], label=f"replace_symbol {rel}:{symbol}", max_checkpoints=max_checkpoints
        )
    write_text(target, new_content, eol)
    snippet = _snippet_around(new_content, start_ln - 1, max(1, len(rep_lines)))
    return True, f"Символ '{symbol}' заменён (lines {start_ln}-{end_ln})\n{snippet}"


def _format_grep_line(line: str, match: re.Match[str], max_len: int = 300) -> str:
    if len(line) <= max_len:
        return line
    start = max(0, match.start() - max_len // 3)
    end = min(len(line), start + max_len)
    if end == len(line):
        start = max(0, end - max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(line) else ""
    return f"{prefix}{line[start:end]}{suffix}"


def grep(
    root: Path,
    pattern: str,
    *,
    file_glob: Optional[str] = None,
    max_matches: int = 100,
    ignore_case: bool = False,
    ignore_dirs: Optional[Set[str]] = None,
    ignore_files: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Ищет регулярное выражение по текстовым файлам проекта с учётом фильтров безопасности."""
    if not pattern:
        return False, "Паттерн поиска пуст."
    flags = re.IGNORECASE if ignore_case else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as e:
        return False, f"Некорректное регулярное выражение: {e}"

    ignored = DEFAULT_IGNORE_DIRS if ignore_dirs is None else ignore_dirs

    if file_glob:
        clean_glob = file_glob.strip().replace("\\", "/")
        if clean_glob.startswith("/") or ".." in clean_glob.split("/"):
            return False, f"Некорректная маска {file_glob}"

    entries, _ = collect_files(root, all_files=True, ignore_dirs=ignored, ignore_files=ignore_files)
    if ignore_files:
        entries = [e for e in entries if e.path.name not in ignore_files]
    if file_glob:
        entries = [e for e in entries if match_glob(e.rel, file_glob)]

    hits: List[str] = []
    truncated = False
    for entry in entries:
        if resolve_inside(root, entry.rel) is None:
            continue
        try:
            text = read_source(entry.path)
        except (OSError, ValueError):
            continue
        for line_no, line in enumerate(text.splitlines(), 1):
            match = regex.search(line)
            if match:
                hits.append(f"{entry.rel}:{line_no}: {_format_grep_line(line, match)}")
                if len(hits) >= max_matches:
                    truncated = True
                    break
        if truncated:
            break

    if not hits:
        return True, f"Совпадений для /{pattern}/ не найдено."
    out = "\n".join(hits)
    if truncated:
        out += f"\n... (обрезано на {max_matches} совпадениях)"
    return True, out