"""Экстрактор скелетов (Python AST + лексический C-family сканер) и трассировщик импортов."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Set, Tuple

from vazir.core.security import is_allowed

CONTROL_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "else", "catch", "do",
    "sizeof", "typeof", "synchronized", "when", "match",
})

_CONTAINER_ALWAYS_KEYWORDS = re.compile(
    r'\b(?:class|interface|trait|impl|namespace|module|extension|mixin|protocol)\b'
)
_CONTAINER_HEAD_RE = re.compile(
    r'^(?:[A-Za-z_]\w*\s+)*(?:struct|enum|record|object)\s+[A-Za-z_]\w*(?:<[^>]*>)?\s*$'
)
_FUNC_DECL_KEYWORDS = re.compile(r'\b(?:fn|func|function|def|fun)\b')


@dataclass
class _LexState:
    in_block_comment: bool = False
    in_quote: Optional[str] = None


def _is_rust_char_literal(line: str, pos: int) -> bool:
    """Отличает символьный литерал Rust ('x', '\\n') от lifetime ('a, 'static)."""
    n = len(line)
    if pos + 2 >= n:
        return False
    if line[pos + 1] == "\\":
        i = pos + 2
        while i < n:
            if line[i] == "\\" and i + 1 < n:
                i += 2
                continue
            return line[i] == "'"
        return False
    return line[pos + 2] == "'"


def _strip_comments_and_strings(
    line: str,
    state: _LexState,
    *,
    is_rust: bool = False,
    is_go: bool = False,
    allow_triple_quotes: bool = False,
) -> str:
    """Возвращает код строки без комментариев и содержимого строковых/символьных литералов."""
    chars: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""

        if state.in_block_comment:
            if ch == "*" and nxt == "/":
                state.in_block_comment = False
                chars.extend((" ", " "))
                i += 2
            else:
                chars.append(" ")
                i += 1
            continue

        if state.in_quote is not None:
            if state.in_quote in ('"""', "'''"):
                if ch == "\\":
                    chars.extend((" ", " ") if i + 1 < n else (" ",))
                    i += 2
                    continue
                if line[i:i + 3] == state.in_quote:
                    state.in_quote = None
                    chars.extend((" ", " ", " "))
                    i += 3
                    continue
                chars.append(" ")
                i += 1
                continue

            if ch == "\\" and not (is_go and state.in_quote == "`"):
                chars.extend((" ", " ") if i + 1 < n else (" ",))
                i += 2
                continue
            if ch == state.in_quote:
                state.in_quote = None
            chars.append(" ")
            i += 1
            continue

        if ch == "/" and nxt == "/":
            chars.extend([" "] * (n - i))
            break
        if ch == "/" and nxt == "*":
            state.in_block_comment = True
            chars.extend((" ", " "))
            i += 2
            continue
        if allow_triple_quotes and line[i:i + 3] in ('"""', "'''"):
            state.in_quote = line[i:i + 3]
            chars.extend((" ", " ", " "))
            i += 3
            continue
        if ch == "'" and is_rust and not _is_rust_char_literal(line, i):
            chars.append(ch)
            i += 1
            continue
        if ch in ('"', "'", "`"):
            state.in_quote = ch
            chars.append(" ")
            i += 1
            continue

        chars.append(ch)
        i += 1

    # Обычные одиночные/двойные кавычки в C-family не переносятся через конец строки.
    if state.in_quote in ('"', "'"):
        state.in_quote = None
    return "".join(chars)


def _extract_signature_span(kept: List[Tuple[str, str]], prefix_code: str) -> Optional[int]:
    """Возвращает индекс начала многострочной сигнатуры функции в `kept`, если перед `{` есть вызов/объявление."""
    combined_parts = [c for _, c in kept] + [prefix_code]
    joined = "\n".join(combined_parts)
    pos = len(joined) - 1
    while pos >= 0 and joined[pos].isspace():
        pos -= 1
    if pos < 0:
        return None

    # Ищем закрывающую скобку списка параметров до ближайшего `;` или `{` или `}`.
    rparen = -1
    scan = pos
    while scan >= 0:
        ch = joined[scan]
        if ch in (";", "{", "}"):
            return None
        if ch == ")":
            rparen = scan
            break
        scan -= 1
    if rparen < 0:
        return None

    # Балансируем круглые скобки назад до `(`.
    p_depth = 0
    lparen = -1
    scan = rparen
    while scan >= 0:
        ch = joined[scan]
        if ch == ")":
            p_depth += 1
        elif ch == "(":
            p_depth -= 1
            if p_depth == 0:
                lparen = scan
                break
        elif ch in (";", "{", "}"):
            return None
        scan -= 1
    if lparen < 0:
        return None

    # Проверяем слово перед `(` на управляющие конструкции.
    before_paren = joined[:lparen].rstrip()
    m_word = re.search(r'([A-Za-z_]\w*)$', before_paren)
    if m_word and m_word.group(1) in CONTROL_KEYWORDS:
        return None

    # Начало сигнатуры — строка после ближайшего `;` / `{` / `}` (или начало буфера).
    stmt_start = max(
        joined.rfind(";", 0, lparen),
        joined.rfind("{", 0, lparen),
        joined.rfind("}", 0, lparen),
    )
    start_offset = stmt_start + 1
    while start_offset < lparen and joined[start_offset] in ("\n", " ", "\t"):
        start_offset += 1

    # Не сворачиваем целиком классы/трейты/impl, даже если у них есть `(...)` в заголовке.
    stmt_head = joined[start_offset:lparen]
    if not _FUNC_DECL_KEYWORDS.search(stmt_head):
        if _CONTAINER_ALWAYS_KEYWORDS.search(stmt_head) or _CONTAINER_HEAD_RE.match(stmt_head.strip()):
            return None

    line_idx = joined[:start_offset].count("\n")
    return min(line_idx, len(kept))


def _slice_utf8_col(line: str, byte_col: int) -> str:
    raw = line.encode("utf-8")
    return raw[:max(0, byte_col)].decode("utf-8", errors="replace")


class UniversalSkeletonExtractor:
    """Сжимает исходный код до сигнатур, докстрингов и диапазонов строк для экономии токенов."""

    @staticmethod
    def extract_python(source_code: str) -> str:
        lines = source_code.splitlines()
        try:
            tree = ast.parse(source_code)
        except SyntaxError as e:
            preview = lines[:120]
            tail = f"\n# ... (обрезано {len(lines) - 120} строк)" if len(lines) > 120 else ""
            header = f"# [SyntaxError at line {e.lineno or '?'}: {e.msg} — показан фрагмент без сжатия]"
            return "\n".join([header, *preview]) + tail

        def _collect_func_spans(nodes: List[ast.stmt], out: List[Tuple[int, int, int, int, str]]) -> None:
            for node in nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    start = node.lineno
                    end = node.end_lineno or start
                    if not node.body:
                        continue
                    first_stmt = node.body[0]
                    is_doc = (
                        isinstance(first_stmt, ast.Expr)
                        and isinstance(first_stmt.value, ast.Constant)
                        and isinstance(first_stmt.value.value, str)
                    )
                    if is_doc and len(node.body) > 1:
                        target_stmt = node.body[1]
                    elif is_doc:
                        # Функция состоит только из docstring: тело не схлопываем, но помечаем диапазон.
                        out.append((start, end, end + 1, 0, ""))
                        continue
                    else:
                        target_stmt = first_stmt

                    cut_start = target_stmt.lineno
                    cut_col = target_stmt.col_offset
                    if 1 <= cut_start <= len(lines):
                        raw_line = lines[cut_start - 1]
                        ws_len = len(raw_line) - len(raw_line.lstrip(" \t"))
                        indent = raw_line[:ws_len] if ws_len > 0 else (" " * (node.col_offset + 4))
                    else:
                        indent = " " * (node.col_offset + 4)
                    out.append((start, end, cut_start, cut_col, indent))
                elif isinstance(node, ast.ClassDef):
                    _collect_func_spans(node.body, out)

        spans: List[Tuple[int, int, int, int, str]] = []
        _collect_func_spans(tree.body, spans)
        if not spans:
            return source_code

        skip_lines: Set[int] = set()
        replacements: dict[int, str] = {}
        annotations: dict[int, str] = {}
        for fn_start, fn_end, cut_start, cut_col, indent in spans:
            if cut_start > fn_end:
                annotations[fn_start] = f"L{fn_start}-{fn_end}"
                continue
            range_tag = f"L{fn_start}" if fn_start == fn_end else f"L{fn_start}-{fn_end}"
            if cut_start == fn_start:
                line = lines[fn_start - 1]
                prefix = _slice_utf8_col(line, cut_col).rstrip()
                replacements[fn_start] = f"{prefix} ...  # {range_tag}"
                for ln in range(fn_start + 1, fn_end + 1):
                    skip_lines.add(ln)
                continue
            replacements[cut_start] = f"{indent}...  # {range_tag}"
            for ln in range(cut_start + 1, fn_end + 1):
                skip_lines.add(ln)

        out_lines: List[str] = []
        for idx, line in enumerate(lines, 1):
            if idx in skip_lines:
                continue
            if idx in replacements:
                out_lines.append(replacements[idx])
            elif idx in annotations:
                out_lines.append(f"{line}  # {annotations[idx]}")
            else:
                out_lines.append(line)
        return "\n".join(out_lines)

    @staticmethod
    def extract_c_family(
        source_code: str,
        *,
        is_rust: bool = False,
        is_go: bool = False,
        allow_triple_quotes: bool = False,
    ) -> str:
        """Срез тел функций для языков с фигурными скобками с учётом строк, комментариев и номеров строк."""
        kept: List[Tuple[str, str, int]] = []
        state = _LexState()
        depth = 0
        body_start = 0
        in_body = False
        active_sig_idx: Optional[int] = None
        active_start_line = 0
        lines = source_code.splitlines()

        for line_no, line in enumerate(lines, 1):
            code_only = _strip_comments_and_strings(
                line,
                state,
                is_rust=is_rust,
                is_go=is_go,
                allow_triple_quotes=allow_triple_quotes,
            )
            opens = code_only.count("{")
            closes = code_only.count("}")

            if in_body:
                depth += opens - closes
                in_body = depth >= body_start
                if not in_body and active_sig_idx is not None:
                    raw_sig, code_sig, sig_ln = kept[active_sig_idx]
                    kept[active_sig_idx] = (f"{raw_sig} // L{active_start_line}-{line_no}", code_sig, sig_ln)
                    active_sig_idx = None
                continue

            s = code_only.strip()
            if re.match(r'^(import|export|package|using|from|#include|use)\b', s):
                kept.append((line, code_only, line_no))
                continue

            if opens:
                brace_idx = code_only.find("{")
                prefix_code = code_only[:brace_idx]
                sig_start = _extract_signature_span([(r, c) for r, c, _ in kept], prefix_code)
                if sig_start is not None:
                    start_line = kept[sig_start][2] if sig_start < len(kept) else line_no
                    sig_lines = [(raw, ln) for raw, _, ln in kept[sig_start:]]
                    del kept[sig_start:]
                    raw_before = line[:brace_idx].rstrip() if brace_idx <= len(line) else ""
                    if raw_before.strip():
                        sig_lines.append((raw_before, line_no))
                    if sig_lines:
                        last_raw, last_ln = sig_lines[-1]
                        sig_lines[-1] = (f"{last_raw.rstrip()} {{ /* ... */ }}", last_ln)
                        for idx, (sl, sl_ln) in enumerate(sig_lines):
                            kept.append((sl, "" if idx < len(sig_lines) - 1 else ";", sl_ln))
                    body_start = depth + opens
                    depth += opens - closes
                    in_body = depth >= body_start
                    if sig_lines:
                        if not in_body:
                            raw_sig, code_sig, sig_ln = kept[-1]
                            kept[-1] = (f"{raw_sig} // L{start_line}-{line_no}", code_sig, sig_ln)
                        else:
                            active_sig_idx = len(kept) - 1
                            active_start_line = start_line
                    continue

            kept.append((line, code_only, line_no))
            depth += opens - closes

        if active_sig_idx is not None and lines:
            raw_sig, code_sig, sig_ln = kept[active_sig_idx]
            kept[active_sig_idx] = (f"{raw_sig} // L{active_start_line}-{len(lines)}", code_sig, sig_ln)

        return "\n".join(raw for raw, _, _ in kept)

    @classmethod
    def extract(cls, source_code: str, file_path: Path) -> str:
        ext = file_path.suffix.lower()
        if ext in {'.py', '.pyi'}:
            return cls.extract_python(source_code)
        if ext in {
            '.dart', '.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs',
            '.java', '.kt', '.kts', '.go', '.rs', '.swift',
            '.cpp', '.c', '.h', '.hpp', '.cc', '.cxx', '.hh', '.hxx', '.cs',
        }:
            return cls.extract_c_family(
                source_code,
                is_rust=(ext == '.rs'),
                is_go=(ext == '.go'),
                allow_triple_quotes=(ext in {'.dart', '.java', '.kt', '.kts', '.cs', '.swift'}),
            )
        return source_code


class UniversalImportTracer:
    """Лёгкий статический поиск локальных зависимостей по import / #include / mod."""

    @staticmethod
    def _trace_python(content: str, file_path: Path, root_path: Path) -> Set[Path]:
        deps: Set[Path] = set()
        try:
            tree = ast.parse(content)
        except SyntaxError:
            py_re = r"^(?:from\s+(\.*)([\w\.]*)\s+import\s+([^\n#]+)|import\s+([\w\.]+))"
            for m in re.finditer(py_re, content, re.MULTILINE):
                dots = len(m.group(1) or '')
                mod = (m.group(2) or m.group(4) or '').strip('.')
                rel_p = mod.replace('.', '/')
                if dots > 0:
                    anchor = file_path.parent
                    for _ in range(dots - 1):
                        anchor = anchor.parent
                    bases = [anchor / rel_p] if rel_p else [anchor]
                else:
                    if not rel_p:
                        continue
                    bases = [root_path / rel_p, file_path.parent / rel_p]
                for base in bases:
                    if rel_p:
                        for cand in (base.with_suffix('.py'), base / '__init__.py'):
                            if cand.is_file():
                                deps.add(cand.resolve())
                    if m.group(3):
                        for item in m.group(3).split(','):
                            sub = item.strip().split()[0] if item.strip() else ''
                            if sub and sub != '*':
                                for sub_cand in ((base / sub).with_suffix('.py'), base / sub / '__init__.py'):
                                    if sub_cand.is_file():
                                        deps.add(sub_cand.resolve())
            return deps

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    rel_p = alias.name.replace('.', '/')
                    for base in (root_path / rel_p, file_path.parent / rel_p):
                        for cand in (base.with_suffix('.py'), base / '__init__.py'):
                            if cand.is_file():
                                deps.add(cand.resolve())
            elif isinstance(node, ast.ImportFrom):
                rel_p = (node.module or '').replace('.', '/')
                if node.level > 0:
                    anchor = file_path.parent
                    for _ in range(node.level - 1):
                        anchor = anchor.parent
                    bases = [anchor / rel_p] if rel_p else [anchor]
                else:
                    if not rel_p:
                        continue
                    bases = [root_path / rel_p, file_path.parent / rel_p]

                for base in bases:
                    if rel_p:
                        for cand in (base.with_suffix('.py'), base / '__init__.py'):
                            if cand.is_file():
                                deps.add(cand.resolve())
                    for alias in node.names:
                        if alias.name == '*':
                            continue
                        for sub_cand in ((base / alias.name).with_suffix('.py'), base / alias.name / '__init__.py'):
                            if sub_cand.is_file():
                                deps.add(sub_cand.resolve())
        return deps

    @classmethod
    def trace(cls, file_path: Path, root_path: Path) -> Set[Path]:
        deps: Set[Path] = set()
        if not file_path.is_file():
            return deps
        try:
            content = file_path.read_text(encoding='utf-8', errors='ignore')
        except OSError:
            return deps

        ext = file_path.suffix.lower()

        if ext in {'.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs'}:
            specifiers: List[str] = []
            for m in re.finditer(
                r"""(?:import|export)\s+(?:[^;'"]*?\s+from\s+)?['"]([^'"]+)['"]""",
                content,
            ):
                specifiers.append(m.group(1))
            for m in re.finditer(r"""(?:import|require)\s*\(\s*['"]([^'"]+)['"]\s*\)""", content):
                specifiers.append(m.group(1))

            js_exts = (
                '', '.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs',
                '/index.ts', '/index.tsx', '/index.js', '/index.jsx',
            )
            for raw in specifiers:
                candidates: List[Path] = []
                if raw.startswith(('@/', '~/')):
                    clean = raw[2:]
                    candidates = [root_path / 'src' / clean, root_path / clean]
                elif raw.startswith('.'):
                    candidates = [(file_path.parent / raw).resolve()]

                for base in candidates:
                    matched = False
                    for test_ext in js_exts:
                        cand = Path(f"{base}{test_ext}")
                        if cand.is_file():
                            deps.add(cand.resolve())
                            matched = True
                            break
                    if not matched and base.suffix.lower() in {'.js', '.jsx', '.mjs', '.cjs'}:
                        for ts_ext in ('.ts', '.tsx', '.mts', '.cts'):
                            cand = base.with_suffix(ts_ext)
                            if cand.is_file():
                                deps.add(cand.resolve())
                                break

        elif ext in {'.py', '.pyi'}:
            deps.update(cls._trace_python(content, file_path, root_path))

        elif ext in {'.c', '.cpp', '.cc', '.cxx', '.h', '.hpp', '.hh', '.hxx'}:
            for m in re.finditer(r'#include\s+["\']([^"\']+)["\']', content):
                inc = m.group(1)
                for base_dir in (file_path.parent, root_path, root_path / 'include'):
                    cand = (base_dir / inc).resolve()
                    if cand.is_file():
                        deps.add(cand)
                        break

        elif ext == '.rs':
            for m in re.finditer(r'^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;', content, re.MULTILINE):
                mod_name = m.group(1)
                search_dirs = [file_path.parent]
                if file_path.stem not in ('mod', 'lib', 'main'):
                    search_dirs.append(file_path.with_suffix(''))
                for base_dir in search_dirs:
                    for cand in (base_dir / f"{mod_name}.rs", base_dir / mod_name / "mod.rs"):
                        if cand.is_file():
                            deps.add(cand.resolve())
                            break

        elif ext == '.dart':
            for m in re.finditer(r"import\s+['\"]([^'\"]+)['\"]", content):
                raw = m.group(1)
                if raw.startswith('dart:'):
                    continue
                if raw.startswith('package:'):
                    cand = root_path / 'lib' / raw.split('/', 1)[-1]
                else:
                    cand = file_path.parent / raw
                if cand.is_file():
                    deps.add(cand.resolve())

        self_resolved = file_path.resolve()
        return {d for d in deps if d != self_resolved and is_allowed(root_path, d)}