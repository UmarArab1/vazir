"""Тесты для vazir.tools (fs, runner, lsp), vazir.context и vazir.ui."""

from pathlib import Path

from vazir.context.mapper import build_changed_summary, collect_files, find_files, render_code_map, render_tree
from vazir.context.notes import add_note, load_notes, notes_block
from vazir.context.skeleton import UniversalImportTracer, UniversalSkeletonExtractor
from vazir.tools.fs import (
    apply_patch,
    apply_patches,
    compute_diff,
    delete_file,
    edit_lines,
    grep,
    move_file,
    preview_patch,
    read_file,
    write_file,
)
from vazir.tools.lsp import LSPClient, LSPManager
from vazir.tools.runner import ExecutionRunner
from vazir.ui import VazirUI


def test_fs_read_write_patch_delete_diff_and_grep(tmp_path: Path):
    ok, msg = write_file(tmp_path, "src/demo.py", "def add(a, b):\n    return a + b\n")
    assert ok, msg

    ok, out = read_file(tmp_path, "src/demo.py", 1, 2)
    assert ok
    assert "1 | def add(a, b):" in out
    assert "2 |     return a + b" in out

    ok, msg = apply_patch(
        tmp_path / "src/demo.py",
        "return a + b",
        "return a + b + 1",
    )
    assert ok
    assert "exact match" in msg
    assert "2 |     return a + b + 1" in msg

    ok, msg = apply_patch(
        tmp_path / "src/demo.py",
        "\t\treturn a + b + 1",
        "\t\treturn a * b",
    )
    assert ok
    assert "smart tabs/indent match" in msg
    assert "    return a * b" in (tmp_path / "src/demo.py").read_text(encoding="utf-8")

    diff = compute_diff("a = 1\n", "a = 2\n", "src/demo.py")
    assert "-a = 1" in diff
    assert "+a = 2" in diff

    ok, hits = grep(tmp_path, r"a \* b")
    assert ok
    assert "src/demo.py:2:" in hits

    ok, _ = delete_file(tmp_path, "src/demo.py")
    assert ok
    assert not (tmp_path / "src/demo.py").exists()

    # CRLF preservation without doubling \r
    crlf_target = tmp_path / "win.txt"
    crlf_target.write_bytes(b"a\r\nb\r\n")
    ok, _ = write_file(tmp_path, "win.txt", "x\r\ny\r\n")
    assert ok
    assert crlf_target.read_bytes() == b"x\r\ny\r\n"


def test_skeleton_c_family_lexical_scanner_and_context(tmp_path: Path):
    c_code = '''#include "hdr.h"
// comment with fake brace {
/* multi-line comment
   with } and {
*/
int multi_sig(
    int a,
    const char *msg
) {
    const char *s = "} fake close";
    if (a > 0) {
        return a;
    }
    return 0;
}

void allman_fn(int x)
{
    int y = x + 1;
}
'''
    skel_c = UniversalSkeletonExtractor.extract(c_code, tmp_path / "test.c")
    assert "int multi_sig(" in skel_c
    assert "const char *msg" in skel_c
    assert ") { /* ... */ }" in skel_c
    assert "void allman_fn(int x) { /* ... */ }" in skel_c
    assert "fake close" not in skel_c
    assert "int y = x + 1;" not in skel_c

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "sub.py").write_text("VAL = 1\n", encoding="utf-8")
    (tmp_path / "lib.py").write_text("def helper(x):\n    \"\"\"doc\"\"\"\n    return x * 2\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "from lib import helper\nfrom pkg import sub\nprint(helper(sub.VAL))\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")

    entries, hidden = collect_files(tmp_path, all_files=False, use_git=False)
    assert [e.rel for e in entries] == ["app.py", "lib.py", "pkg/__init__.py", "pkg/sub.py"]
    assert hidden == 1
    assert "app.py" in "\n".join(render_tree(entries))

    deps = UniversalImportTracer.trace(tmp_path / "app.py", tmp_path)
    assert (tmp_path / "lib.py").resolve() in deps
    assert (tmp_path / "pkg" / "sub.py").resolve() in deps

    ok, note_msg = add_note(tmp_path, "Use pytest for checks")
    assert ok
    assert "NOTES.md" in note_msg
    assert "Use pytest for checks" in load_notes(tmp_path)
    assert "PROJECT NOTES (.ai/NOTES.md):" in notes_block(tmp_path)

    ok_chg, msg_chg = build_changed_summary(tmp_path)
    assert not ok_chg
    assert "git" in msg_chg


def test_apply_patches_atomic_and_grep_ignores_ignored_dirs(tmp_path: Path):
    target = tmp_path / "mod.py"
    target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

    ok_fail, msg_fail = apply_patches(target, [("a = 1", "a = 10"), ("missing", "x")])
    assert not ok_fail
    assert "Правка #2" in msg_fail
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\nc = 3\n"

    ok, msg = apply_patches(target, [("a = 1", "a = 10"), ("c = 3", "c = 30")])
    assert ok
    assert "Применено правок: 2" in msg
    assert target.read_text(encoding="utf-8") == "a = 10\nb = 2\nc = 30\n"

    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "x.js").write_text("NEEDLE\n", encoding="utf-8")
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "app.js").write_text("NEEDLE\n", encoding="utf-8")

    ok_g, hits = grep(tmp_path, "NEEDLE", file_glob="**/*.js")
    assert ok_g
    assert "src/app.js:1:" in hits
    assert "node_modules" not in hits


def test_skeleton_line_numbers_syntax_error_find_files_and_ui_logo(tmp_path: Path, capsys):
    py_src = (
        "# top comment\n"
        "def greet(name: str) -> str:\n"
        "    \"\"\"Return greeting.\"\"\"\n"
        "    msg = f'hi {name}'\n"
        "    return msg\n"
    )
    skel_py = UniversalSkeletonExtractor.extract(py_src, tmp_path / "g.py")
    assert "# top comment" in skel_py
    assert '"""Return greeting."""' in skel_py
    assert "# L2-5" in skel_py
    assert "msg = f'hi {name}'" not in skel_py

    broken_py = "def broken(:\n    pass\n"
    skel_bad = UniversalSkeletonExtractor.extract(broken_py, tmp_path / "bad.py")
    assert "SyntaxError" in skel_bad

    c_src = "int f(int x) {\n    return x + 1;\n}\n"
    skel_c = UniversalSkeletonExtractor.extract(c_src, tmp_path / "f.c")
    assert "// L1-3" in skel_c

    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "one.py").write_text("x = 1\n", encoding="utf-8")
    ok_f, found = find_files(tmp_path, "*.py", sub_path="sub")
    assert ok_f
    assert "sub/one.py" in found

    entries, _ = collect_files(tmp_path, all_files=False, use_git=False)
    code_map = render_code_map(tmp_path, entries, depth=1)
    assert "sub/" in code_map

    ui = VazirUI(force_plain=True, enable_history=False)
    ui.show_banner("0.1.0", "demo")
    ui.show_stats(2, 1500, 200, 0.0123, "gpt-4.1")
    out = capsys.readouterr().out
    assert "██╗   ██╗" in out
    assert "[gpt-4.1 · шагов 2 · ↑1.5k ↓200 · $0.0123]" in out


def test_move_file_and_edit_lines(tmp_path: Path):
    from vazir.core.safety import SafetyManager

    ok, _ = write_file(tmp_path, "old.py", "a = 1\nb = 2\nc = 3\nd = 4\n")
    assert ok

    ok_edit, msg_edit = edit_lines(tmp_path / "old.py", 2, 3, "b = 20\nc = 30")
    assert ok_edit
    assert "line range" in msg_edit
    assert (tmp_path / "old.py").read_text(encoding="utf-8") == "a = 1\nb = 20\nc = 30\nd = 4\n"

    ok_mv, msg_mv = move_file(tmp_path, "old.py", "pkg/new.py")
    assert ok_mv
    assert not (tmp_path / "old.py").exists()
    assert (tmp_path / "pkg/new.py").is_file()

    ok_rb, _ = SafetyManager.rollback(tmp_path)
    assert ok_rb
    assert (tmp_path / "old.py").is_file()
    assert not (tmp_path / "pkg/new.py").exists()


def test_preview_patch_and_ui_confirm_edit(tmp_path: Path, monkeypatch, capsys):
    target = tmp_path / "code.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")

    ok, diff, err = preview_patch(tmp_path, "code.py", "b = 2", "b = 20")
    assert ok and not err
    assert "+b = 20" in diff
    # Диск не должен меняться при preview_patch
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\n"

    ui = VazirUI(force_plain=True, enable_history=False)
    answers = iter(["y", "a", "n"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert ui.confirm_edit("apply_patch: code.py", diff) == "allow"
    assert ui.confirm_edit("apply_patch: code.py", diff) == "allow_all"
    assert ui.confirm_edit("apply_patch: code.py", diff) == "skip"
    capsys.readouterr()


def test_patch_no_checkpoint_on_fail_read_pagination_rust_lifetimes_and_cancel(tmp_path: Path):
    import threading
    from vazir.core.safety import SafetyManager
    from vazir.tools.fs import patch_file

    target = tmp_path / "demo.py"
    target.write_text("x = 1\n", encoding="utf-8")
    ok_fail, _ = patch_file(tmp_path, "demo.py", "missing", "y = 2")
    assert not ok_fail
    assert SafetyManager.list_checkpoints(tmp_path) == []

    # edit_lines сохраняет ведущую пустую строку
    ok_el, _ = edit_lines(target, 1, 1, "\nx = 2\n")
    assert ok_el
    assert target.read_text(encoding="utf-8") == "\nx = 2\n"

    # read_file с max_lines показывает подсказку пагинации
    big = tmp_path / "big.py"
    big.write_text("\n".join(f"line_{i}" for i in range(1, 31)), encoding="utf-8")
    ok_r, paged_out = read_file(tmp_path, "big.py", max_lines=10)
    assert ok_r
    assert "показаны строки 1-10 из 30" in paged_out

    # Rust lifetimes не ломают извлечение скелета
    rust_code = (
        "pub fn parse<'a, 'b>(input: &'a str, tag: &'b str) -> &'a str {\n"
        "    let ch = '\\n';\n"
        "    let _ = ch;\n"
        "    input\n"
        "}\n"
    )
    skel_rs = UniversalSkeletonExtractor.extract(rust_code, tmp_path / "lib.rs")
    assert "pub fn parse<'a, 'b>" in skel_rs
    assert "{ /* ... */ } // L1-5" in skel_rs
    assert "let ch =" not in skel_rs

    # ExecutionRunner прерывается через cancel_event
    ev = threading.Event()
    ev.set()
    ok_c, msg_c = ExecutionRunner.run_streaming(
        'python -c "import time; time.sleep(5)"',
        tmp_path,
        confirm_fn=lambda _: True,
        cancel_event=ev,
    )
    assert not ok_c
    assert "CANCELLED" in msg_c

    # LSP честно сообщает о таймауте вместо ложного OK
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
    lsp = LSPManager(tmp_path, timeout=0.05)

    class _TimeoutClient:
        command = ["pyright-langserver", "--stdio"]
        _last_timed_out = True

        def check_file(self, file_path, language_id):
            return []

        def stop(self):
            pass

    lsp.resolve_server = lambda p: ("python", ["pyright-langserver", "--stdio"])  # type: ignore[method-assign]
    lsp._clients[LSPManager._client_key(["pyright-langserver", "--stdio"])] = _TimeoutClient()  # type: ignore[assignment]
    ok_lsp, diags_lsp, status_lsp = lsp.check_file("mod.py")
    assert ok_lsp and diags_lsp == []
    assert "тайм-аут" in status_lsp


def test_new_tools_repo_rules_fuzzy_patch_replace_symbol_and_lsp_semantic(tmp_path: Path):
    from vazir.context.mapper import GitDetector
    from vazir.context.notes import repo_rules_block
    from vazir.tools.fs import read_files, replace_symbol

    # Read-only правила репозитория AGENTS.md / VAZIR.md
    (tmp_path / "AGENTS.md").write_text("Always keep diffs minimal.\n", encoding="utf-8")
    (tmp_path / "VAZIR.md").write_text("Use pytest.\n", encoding="utf-8")
    rules = repo_rules_block(tmp_path)
    assert "REPOSITORY RULES (VAZIR.md, read-only):" in rules
    assert "REPOSITORY RULES (AGENTS.md, read-only):" in rules
    assert "Always keep diffs minimal." in rules

    # Пакетное чтение read_files
    (tmp_path / "a.py").write_text("line1\nline2\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    ok_rf, out_rf = read_files(tmp_path, [{"path": "a.py", "start_line": 2, "end_line": 2}, {"path": "b.py"}])
    assert ok_rf and "line2" in out_rf and "def foo():" in out_rf

    # grep игнорирует ignore_files (lock-файлы)
    (tmp_path / "package-lock.json").write_text("UNIQUE_NEEDLE_123\n", encoding="utf-8")
    ok_gr, hits_gr = grep(tmp_path, "UNIQUE_NEEDLE_123", ignore_files={"package-lock.json"})
    assert ok_gr and "не найдено" in hits_gr

    # difflib подсказка при неудачном apply_patch
    target = tmp_path / "sample.py"
    target.write_text("def calculate_total(price, tax):\n    return price + tax\n", encoding="utf-8")
    ok_bad, msg_bad = apply_patch(target, "def calculate_totl(price, tax):\n    return price - tax", "pass")
    assert not ok_bad
    assert "Ближайшие похожие фрагменты" in msg_bad
    assert "calculate_total" in msg_bad

    dup = tmp_path / "dup.py"
    dup.write_text("x = 1\ny = 2\nx = 1\n", encoding="utf-8")
    ok_dup, msg_dup = apply_patch(dup, "x = 1", "x = 9")
    assert not ok_dup
    assert "1, 3" in msg_dup

    # replace_symbol по имени функции и метода класса (с валидацией синтаксиса)
    mod = tmp_path / "svc.py"
    mod.write_text(
        "class Calc:\n"
        "    def add(self, a, b):\n"
        "        return a + b\n"
        "\n"
        "def ping():\n"
        "    return 'pong'\n",
        encoding="utf-8",
    )
    ok_sym_bad, msg_sym_bad = replace_symbol(tmp_path, "svc.py", "ping", "def ping(:\n    pass")
    assert not ok_sym_bad and "SyntaxError" in msg_sym_bad
    ok_sym, _ = replace_symbol(tmp_path, "svc.py", "Calc.add", "def add(self, a, b):\n    return a + b + 1")
    assert ok_sym and "a + b + 1" in mod.read_text(encoding="utf-8")

    # GitDetector блокирует выход за пределы проекта
    ok_gd, msg_gd = GitDetector.get_diff(tmp_path, path="../outside.txt")
    assert not ok_gd and "Заблокировано" in msg_gd

    # LSPManager.get_symbols fallback через Python AST + definition/references с мок-клиентом
    lsp = LSPManager(tmp_path)
    lsp.resolve_server = lambda p: None  # type: ignore[method-assign]
    ok_gs, syms = lsp.get_symbols("svc.py")
    assert ok_gs and "class Calc" in syms and "def add" in syms and "def ping" in syms

    class _FakeSemanticClient:
        command = ["pyright-langserver", "--stdio"]

        def find_definition(self, file_path, language_id, line, column):
            return [{"uri": (tmp_path / "svc.py").resolve().as_uri(), "range": {"start": {"line": 1, "character": 4}}}]

        def find_references(self, file_path, language_id, line, column):
            return [{"uri": (tmp_path / "a.py").resolve().as_uri(), "range": {"start": {"line": 0, "character": 0}}}]

        def stop(self):
            pass

    lsp.resolve_server = lambda p: ("python", ["pyright-langserver", "--stdio"])  # type: ignore[method-assign]
    lsp._clients[LSPManager._client_key(["pyright-langserver", "--stdio"])] = _FakeSemanticClient()  # type: ignore[assignment]
    ok_def, out_def = lsp.find_definition("svc.py", 2, 5)
    ok_ref, out_ref = lsp.find_references("svc.py", 2, 5)
    assert ok_def and "svc.py:2:5" in out_def
    assert ok_ref and "a.py:1:1" in out_ref


def test_runner_confirm_fn_lsp_and_ui(tmp_path: Path, capsys):
    assert ExecutionRunner.is_trusted("pytest -q")
    assert not ExecutionRunner.is_trusted("pytest; rm -rf /")
    assert not ExecutionRunner.is_trusted("pytest\rrm -rf /")
    assert not ExecutionRunner.is_trusted("curl http://example.com")

    # Недоверенная команда без confirm_fn отклоняется безопасно без input()
    ok, msg = ExecutionRunner.run_streaming('python -c "print(1)"', tmp_path)
    assert not ok
    assert "denied" in msg

    # С confirm_fn -> True выполняется и стримит строки
    streamed = []
    ok, out = ExecutionRunner.run_streaming(
        'python -c "print(123)"',
        tmp_path,
        on_line=streamed.append,
        confirm_fn=lambda cmd: "123" in cmd,
    )
    assert ok
    assert "123" in streamed
    assert "SUCCESS" in out

    (tmp_path / "sample.unknownext").write_text("x", encoding="utf-8")
    lsp = LSPManager(tmp_path)
    ok, diags, msg = lsp.check_file("sample.unknownext")
    assert ok
    assert diags == []
    assert "не установлен" in msg

    client = LSPClient(["fake"], tmp_path, timeout=0.05)
    assert client._read_message() is None
    sent = []
    client._send = sent.append  # type: ignore[method-assign]
    client._inbox.put({"jsonrpc": "2.0", "id": 99, "method": "workspace/configuration", "params": {"items": [{}]}})
    assert client._read_message() is not None
    assert sent == [{"jsonrpc": "2.0", "id": 99, "result": [{}]}]

    ui = VazirUI(force_plain=True)
    assert ui.force_plain is True
    ui.show_event("diff", "-a\n+b")
    captured = capsys.readouterr().out
    assert "+b" in captured

    ui_auto = VazirUI()
    assert ui_auto.force_plain is False
    ui_auto.show_info("  - gemini-default [key found] /tree [depth]")
    out_auto = capsys.readouterr().out
    assert "[key found]" in out_auto
    assert "[depth]" in out_auto
