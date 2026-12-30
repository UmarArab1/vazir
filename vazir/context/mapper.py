"""Карта проекта, ASCII-дерево и GitDetector без побочных эффектов вывода."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

from vazir.core.config import (
    CODE_EXTENSIONS,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_FILES,
    MAX_TEXT_BYTES,
)
from vazir.core.security import is_allowed, is_secret, resolve_inside


def fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 ** 2:.1f} MB"


def fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def estimate_tokens(text: str) -> int:
    return max(1, int(len(text) / 3.2)) if text else 0


def count_lines(path: Path, size: int) -> Optional[int]:
    if size > MAX_TEXT_BYTES:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b'\0' in data[:8192]:
        return None
    return data.count(b'\n') + (1 if data and not data.endswith(b'\n') else 0)


class GitDetector:
    """Обнаружение отслеживаемых, изменённых файлов и read-only сводок через git."""

    @staticmethod
    def _git_text(root: Path, *args: str) -> Tuple[bool, str]:
        try:
            res = subprocess.run(
                ['git', *args],
                cwd=root,
                capture_output=True,
                encoding='utf-8',
                errors='replace',
            )
        except OSError as e:
            return False, f"git недоступен: {e}"
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            return False, err or f"git exited with code {res.returncode}"
        return True, res.stdout

    @staticmethod
    def _git(root: Path, *args: str) -> Optional[List[str]]:
        try:
            res = subprocess.run(
                ['git', *args],
                cwd=root,
                capture_output=True,
                encoding='utf-8',
                errors='replace',
            )
        except OSError:
            return None
        if res.returncode != 0:
            return None
        return [n for n in res.stdout.split('\0') if n]

    @classmethod
    def get_tracked_files(cls, root: Path) -> Optional[Set[Path]]:
        names = cls._git(root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')
        if names is None:
            return None
        files: Set[Path] = set()
        for n in names:
            p = root / n
            if n.endswith('/') or p.is_dir():
                inner = cls.get_tracked_files(p)
                if inner is not None:
                    files |= inner
            else:
                files.add(p.resolve())
        return files

    @classmethod
    def get_changed_files(cls, root: Path) -> Optional[List[str]]:
        changed = cls._git(root, 'diff', '--name-only', '-z', '--relative', 'HEAD')
        if changed is None:
            changed = cls._git(root, 'diff', '--name-only', '-z', '--relative')
        untracked = cls._git(root, 'ls-files', '-z', '--others', '--exclude-standard')
        if changed is None or untracked is None:
            return None
        return list(dict.fromkeys(changed + untracked))

    @classmethod
    def get_status_summary(cls, root: Path) -> Tuple[bool, str]:
        ok, out = cls._git_text(root, 'status', '--short', '--branch')
        if not ok:
            return False, f"Не удалось получить git status: {out}"
        return True, out.strip() or "Рабочее дерево чистое."

    @classmethod
    def get_diff(cls, root: Path, *, path: str = "", staged: bool = False) -> Tuple[bool, str]:
        args = ['diff']
        if staged:
            args.append('--cached')
        clean = path.strip()
        if clean:
            target = resolve_inside(root, clean)
            if target is None:
                return False, f"Заблокировано (вне проекта или секрет): {path}"
            rel = target.relative_to(root.resolve()).as_posix()
            args.extend(['--', rel])
        ok, out = cls._git_text(root, *args)
        if not ok:
            return False, f"Не удалось получить git diff: {out}"
        return True, out.strip() or "Изменений (diff) нет."

    @classmethod
    def get_log(cls, root: Path, *, count: int = 10, path: str = "") -> Tuple[bool, str]:
        n = max(1, min(100, int(count)))
        args = ['log', f'-n{n}', '--oneline', '--decorate']
        clean = path.strip()
        if clean:
            target = resolve_inside(root, clean)
            if target is None:
                return False, f"Заблокировано (вне проекта или секрет): {path}"
            rel = target.relative_to(root.resolve()).as_posix()
            args.extend(['--', rel])
        ok, out = cls._git_text(root, *args)
        if not ok:
            return False, f"Не удалось получить git log: {out}"
        return True, out.strip() or "История коммитов пуста."


class FileEntry(NamedTuple):
    path: Path
    rel: str
    size: int


def collect_files(
    root: Path,
    *,
    all_files: bool,
    use_git: bool = True,
    skip_paths: Optional[Set[Path]] = None,
    ignore_dirs: Optional[Set[str]] = None,
    ignore_files: Optional[Set[str]] = None,
    max_files: Optional[int] = None,
    on_info: Optional[Callable[[str], None]] = None,
) -> Tuple[List[FileEntry], int]:
    """Возвращает (файлы, число скрытых секретных файлов)."""
    ignored_dirs = DEFAULT_IGNORE_DIRS if ignore_dirs is None else ignore_dirs
    ignored_files = DEFAULT_IGNORE_FILES if ignore_files is None else ignore_files
    tracked = GitDetector.get_tracked_files(root) if use_git else None
    excluded = {p.resolve() for p in skip_paths} if skip_paths else set()

    entries: List[FileEntry] = []
    hidden = 0
    skipped = 0
    truncated = False

    root_resolved = root.resolve()
    for cur, dirs, names in os.walk(root_resolved):
        dirs[:] = [d for d in dirs if d not in ignored_dirs]
        for name in names:
            p = Path(cur) / name
            if is_secret(p):
                hidden += 1
                continue
            if name == '.DS_Store':
                continue
            if not all_files:
                if name in ignored_files:
                    continue
                if p.suffix.lower() not in CODE_EXTENSIONS and name != 'Makefile':
                    continue
            # Избегаем дорогого resolve()/_getfinalpathname на каждом обычном файле в Windows.
            is_link = p.is_symlink()
            resolved = p.resolve() if (is_link or tracked is not None or excluded) else p
            if not is_allowed(root_resolved, resolved):
                continue
            if excluded and resolved in excluded:
                continue
            if tracked is not None and resolved not in tracked:
                skipped += 1
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            entries.append(FileEntry(p, p.relative_to(root_resolved).as_posix(), size))
            if max_files is not None and len(entries) >= max_files:
                truncated = True
                break
        if truncated:
            break

    if skipped and on_info is not None:
        on_info(f"Git-фильтр скрыл файлов: {skipped} (.gitignore / вложенные репозитории)")
    if truncated and on_info is not None:
        on_info(f"Показаны первые {max_files} файлов (каталог слишком большой).")
    entries.sort(key=lambda e: e.rel)
    return entries, hidden


def _subtree_stats(node: Dict[str, Any]) -> Tuple[int, int]:
    files = size = 0
    for child in node.values():
        f, s = _subtree_stats(child) if isinstance(child, dict) else (1, child.size)
        files += f
        size += s
    return files, size


def render_tree(entries: List[FileEntry], depth: int = 0) -> List[str]:
    """ASCII-дерево. depth > 0 сворачивает каталоги глубже depth-го уровня в одну строку."""
    tree: Dict[str, Any] = {}
    for e in entries:
        parts = e.rel.split('/')
        node = tree
        for d in parts[:-1]:
            node = node.setdefault(d, {})
        node[parts[-1]] = e

    lines: List[str] = []

    def walk(node: Dict[str, Any], prefix: str, level: int) -> None:
        items = sorted(node.items(), key=lambda kv: (not isinstance(kv[1], dict), kv[0].lower()))
        for i, (name, child) in enumerate(items):
            last = i == len(items) - 1
            branch = "└── " if last else "├── "
            if not isinstance(child, dict):
                lines.append(f"{prefix}{branch}{name}  [{fmt_size(child.size)}]")
            elif depth and level + 1 >= depth:
                n, s = _subtree_stats(child)
                lines.append(f"{prefix}{branch}{name}/  … {n} файлов, {fmt_size(s)}")
            else:
                lines.append(f"{prefix}{branch}{name}/")
                walk(child, prefix + ("    " if last else "│   "), level + 1)

    walk(tree, "", 0)
    return lines


def render_full_map(root: Path, entries: List[FileEntry], hidden: int, depth: int) -> str:
    total = sum(e.size for e in entries)
    lines = [
        f"PROJECT TREE: {root.name} | FILES: {len(entries)} | SIZE: {fmt_size(total)}",
    ]
    if hidden:
        lines.append(f"HIDDEN: {hidden} секретных файлов (.env, ключи) не показаны")
    lines += ["", f"{root.name}/", *render_tree(entries, depth)]
    return "\n".join(lines)


def match_glob(rel_posix: str, pattern: str) -> bool:
    """Сопоставляет posix-путь с маской (*, **, ?), поддерживая **/ на Python 3.10+."""
    norm = pattern.strip().lstrip("./").replace("\\", "/")
    if not norm or norm == "*":
        return True
    if "/" not in norm and "**" not in norm:
        target = rel_posix.rsplit("/", 1)[-1]
    else:
        target = rel_posix
    parts: List[str] = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        if norm.startswith("**/", i):
            parts.append("(?:.+/)?")
            i += 3
        elif norm.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm[i]))
            i += 1
    parts.append("$")
    return re.match("".join(parts), target) is not None


def filter_entries(entries: List[FileEntry], sub_path: str = "") -> List[FileEntry]:
    clean = sub_path.strip().strip("/").replace("\\", "/")
    if not clean or clean == ".":
        return entries
    prefix = clean + "/"
    return [e for e in entries if e.rel == clean or e.rel.startswith(prefix)]


def find_files(
    root: Path,
    pattern: str = "*",
    *,
    sub_path: str = "",
    max_results: int = 200,
    ignore_dirs: Optional[Set[str]] = None,
    ignore_files: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Ищет файлы по маске внутри проекта с учётом ignore_dirs и фильтров безопасности."""
    clean_sub = sub_path.strip()
    if clean_sub and clean_sub != ".":
        target = resolve_inside(root, clean_sub)
        if target is None:
            return False, f"Заблокировано (вне проекта или секрет): {sub_path}"
        if not target.exists():
            return False, f"Каталог не найден: {sub_path}"

    entries, _ = collect_files(
        root,
        all_files=True,
        ignore_dirs=ignore_dirs,
        ignore_files=ignore_files,
    )
    scoped = filter_entries(entries, clean_sub)
    matched = [e for e in scoped if match_glob(e.rel, pattern)]
    if not matched:
        return True, f"Файлов по маске '{pattern}' не найдено."

    truncated = len(matched) > max_results
    shown = matched[:max_results]
    lines = [f"{e.rel}  [{fmt_size(e.size)}]" for e in shown]
    if truncated:
        lines.append(f"... (показаны первые {max_results} из {len(matched)} файлов)")
    return True, "\n".join(lines)


def render_code_map(
    root: Path,
    entries: List[FileEntry],
    *,
    include_loc: Optional[bool] = None,
    depth: int = 0,
) -> str:
    if depth > 0:
        total = sum(e.size for e in entries)
        lines = [
            f"PROJECT CODE MAP: {root.name} | TOTAL FILES: {len(entries)} | SIZE: {fmt_size(total)}",
            "",
            f"{root.name}/",
            *render_tree(entries, depth),
        ]
        return "\n".join(lines)

    count_loc = (len(entries) <= 200) if include_loc is None else include_loc
    lines = [
        f"PROJECT CODE MAP: {root.name} | TOTAL FILES: {len(entries)}",
        "-" * 80,
    ]
    for idx, e in enumerate(entries, 1):
        loc = count_lines(e.path, e.size) if count_loc else None
        loc_s = f"{loc:>6} L" if loc is not None else "     -"
        lines.append(f"{idx:03d} | {e.rel:<55} | {e.size / 1024:6.1f} KB | {loc_s}")
    return "\n".join(lines)


def build_changed_summary(root: Path) -> Tuple[bool, str]:
    changed = GitDetector.get_changed_files(root)
    if changed is None:
        return False, "Не удалось получить изменения: это не git-репозиторий или git недоступен."
    if not changed:
        return True, "Изменённых файлов в git нет."
    return True, "\n".join(f"  • {c}" for c in changed)
