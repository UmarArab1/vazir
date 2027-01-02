"""Реестр и диспетчер инструментов AgentLoop."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from vazir.agent.subagents import run_subagent_task
from vazir.agent.tool_schemas import DEFERRED_TOOLSETS, TOOL_TO_TOOLSET
from vazir.context.mapper import (
    GitDetector,
    collect_files,
    filter_entries,
    find_files,
    render_code_map,
    render_full_map,
)
from vazir.context.notes import add_note
from vazir.context.skeleton import UniversalImportTracer, UniversalSkeletonExtractor
from vazir.core.config import PLAN_SAFE_COMMANDS, SHELL_META
from vazir.core.security import redact_secrets, resolve_host_path, resolve_inside
from vazir.tools.desktop import key_type, mouse_click, screen_capture, ui_tree
from vazir.tools.fs import (
    compute_diff,
    delete_file,
    grep,
    move_file,
    patch_file,
    read_file,
    read_files,
    read_source,
    replace_symbol,
    write_file,
)
from vazir.tools.github import (
    gh_alerts,
    gh_blob,
    gh_comment,
    gh_create_pr,
    gh_issue,
    gh_list,
    gh_post_review,
    gh_pr,
    gh_run,
    gh_search,
)
from vazir.tools.net import (
    download_file,
    http_request,
    listening_ports,
    port_probe,
    ssh_exec,
    web_fetch,
    web_search,
)
from vazir.tools.runner import ExecutionRunner
from vazir.tools.system import (
    clipboard_read,
    clipboard_write,
    desktop_notify,
    open_target,
    process_kill,
    process_list,
    service_control,
    system_info,
)

if TYPE_CHECKING:
    from vazir.agent.loop import AgentLoop, AgentState
    from vazir.agent.router import ToolCall

_NOTE_PREFIX = "Записать в .ai/NOTES.md:"
_REDACT_TOOLS = frozenset({
    "run_command", "system_info", "http_request", "process_list",
    "task_output", "ssh_exec", "clipboard_read",
})


@dataclass
class DispatchOutcome:
    ok: bool
    output: str
    modified_path: Optional[str] = None
    diff_text: str = ""
    images: List[Dict[str, str]] = field(default_factory=list)


ToolHandler = Callable[["AgentLoop", Dict[str, Any], Optional["AgentState"], int, bool], DispatchOutcome]


def _handle_read_file(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        start_line = int(args["start_line"]) if args.get("start_line") is not None else 1
        end_line = int(args["end_line"]) if args.get("end_line") is not None else None
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректные аргументы start_line/end_line (ожидаются целые числа).")
    rel = str(args.get("path", ""))
    target = resolve_inside(loop.root, rel)
    norm = loop._norm_rel(rel)
    sig = loop._file_sig(target) if target is not None and target.is_file() else None
    cache_key = (norm, start_line, end_line)
    if state is not None and sig is not None:
        with loop._state_lock:
            cached_entry = state.read_cache.get(cache_key, (0, -1, -1))
        if cached_entry[1:] == sig:
            return DispatchOutcome(
                True,
                f"[Файл {norm} (lines {start_line}-{end_line or 'EOF'}) не менялся со шага {cached_entry[0]}]",
            )
    if target is None and loop.access_level != "repo":
        host_p = resolve_host_path(loop.root, rel, access_level=loop.access_level)
        if host_p is not None and host_p.is_file():
            try:
                h_lines = read_source(host_p).split("\n")
                h_total = len(h_lines)
                s_ln = max(1, start_line)
                e_ln = h_total if end_line is None else min(h_total, end_line)
                if end_line is None and (e_ln - s_ln + 1) > 400:
                    e_ln = s_ln + 399
                w = len(str(e_ln))
                numbered = [f"{i:>{w}} | {h_lines[i - 1]}" for i in range(s_ln, e_ln + 1)]
                return DispatchOutcome(True, "\n".join([f"# {host_p} (lines {s_ln}-{e_ln} of {h_total})", *numbered]))
            except (OSError, ValueError) as exc:
                return DispatchOutcome(False, f"Не удалось прочитать {rel}: {exc}")
        return DispatchOutcome(False, f"Заблокировано или файл не найден (access={loop.access_level}): {rel}")
    ok, out = read_file(loop.root, rel, start_line, end_line, max_lines=400)
    if ok and state is not None and sig is not None:
        with loop._state_lock:
            state.read_cache[cache_key] = (step_idx, sig[0], sig[1])
            state.file_read_versions[norm] = sig
    return DispatchOutcome(ok, out)


def _handle_read_files(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    raw_files = args.get("files")
    if not isinstance(raw_files, list):
        return DispatchOutcome(False, "Ожидается массив files.")
    ok, out = read_files(loop.root, raw_files, max_lines_each=400)
    if ok and state is not None:
        with loop._state_lock:
            for entry in raw_files[:20]:
                if isinstance(entry, dict) and entry.get("path"):
                    p_rel = str(entry["path"])
                    t = resolve_inside(loop.root, p_rel)
                    if t is not None and t.is_file():
                        s = loop._file_sig(t)
                        if s is not None:
                            state.file_read_versions[loop._norm_rel(p_rel)] = s
    return DispatchOutcome(ok, out)


def _handle_replace_symbol(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    rel = str(args.get("path", ""))
    symbol = str(args.get("symbol", ""))
    replacement = str(args.get("replacement", ""))
    norm = loop._norm_rel(rel)
    target = resolve_inside(loop.root, rel)
    if state is not None and target is not None:
        with loop._state_lock:
            known_sig = state.file_read_versions.get(norm)
        if known_sig is not None:
            cur_sig = loop._file_sig(target)
            if cur_sig is not None and cur_sig != known_sig:
                return DispatchOutcome(
                    False,
                    f"Файл {norm} изменился после последнего чтения — перечитайте его через read_file перед replace_symbol.",
                )
    old_text = loop._snapshot_text(rel)
    ok, out = replace_symbol(loop.root, rel, symbol, replacement, max_checkpoints=loop.config.project.max_checkpoints)
    diff_text = ""
    modified = None
    if ok:
        modified = norm
        if old_text is not None:
            diff_text = compute_diff(old_text, loop._snapshot_text(rel) or "", modified)
        loop._invalidate_file_cache(state, modified)
        if state is not None and target is not None:
            sig = loop._file_sig(target)
            if sig is not None:
                with loop._state_lock:
                    state.file_read_versions[modified] = sig
    return DispatchOutcome(ok, out, modified_path=modified, diff_text=diff_text)


def _handle_get_skeleton(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    rel = str(args.get("path", ""))
    target = resolve_inside(loop.root, rel)
    if target is None:
        return DispatchOutcome(False, f"Заблокировано (вне проекта, секрет или пустой путь): {rel}")
    if not target.is_file():
        return DispatchOutcome(False, f"Файл не найден: {rel}")
    try:
        raw = read_source(target)
        skel = UniversalSkeletonExtractor.extract(raw, target)
        if args.get("with_deps"):
            deps = sorted(UniversalImportTracer.trace(target, loop.root))[:6]
            parts = [skel]
            for dep in deps:
                try:
                    dep_raw = read_source(dep)
                    dep_rel = dep.relative_to(loop.root).as_posix()
                    parts.append(
                        f"# --- DEPENDENCY SKELETON: {dep_rel} ---\n"
                        + UniversalSkeletonExtractor.extract(dep_raw, dep)
                    )
                except (OSError, ValueError):
                    continue
            skel = "\n\n".join(parts)
        return DispatchOutcome(True, skel)
    except (OSError, ValueError) as e:
        return DispatchOutcome(False, f"Не удалось прочитать {rel}: {e}")


def _handle_write_file(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    rel = str(args.get("path", ""))
    content = str(args.get("content", ""))
    norm = loop._norm_rel(rel)
    target = resolve_inside(loop.root, rel)
    if state is not None and target is not None:
        with loop._state_lock:
            known_sig = state.file_read_versions.get(norm)
        if known_sig is not None:
            cur_sig = loop._file_sig(target)
            if cur_sig is not None and cur_sig != known_sig:
                return DispatchOutcome(
                    False,
                    f"Файл {norm} изменился после последнего чтения — перечитайте его через read_file перед write_file.",
                )
    old_text = loop._snapshot_text(rel) or ""
    ok, out = write_file(loop.root, rel, content, max_checkpoints=loop.config.project.max_checkpoints)
    diff_text = ""
    modified = None
    if ok:
        modified = norm
        diff_text = compute_diff(old_text, content.replace("\r\n", "\n"), modified)
        loop._invalidate_file_cache(state, modified)
        if state is not None and target is not None:
            sig = loop._file_sig(target)
            if sig is not None:
                with loop._state_lock:
                    state.file_read_versions[modified] = sig
    return DispatchOutcome(ok, out, modified_path=modified, diff_text=diff_text)


def _handle_apply_patch(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    rel = str(args.get("path", ""))
    norm = loop._norm_rel(rel)
    target = resolve_inside(loop.root, rel)
    known_sig: Optional[Tuple[int, int]] = None
    if state is not None:
        with loop._state_lock:
            known_sig = state.file_read_versions.get(norm)
    if target is not None and known_sig is not None:
        cur_sig = loop._file_sig(target)
        if cur_sig is not None and cur_sig != known_sig:
            return DispatchOutcome(
                False,
                f"Файл {norm} изменился после последнего чтения — перечитайте его через read_file перед apply_patch.",
            )
    old_text = loop._snapshot_text(rel)
    raw_edits = args.get("edits")
    edits: Optional[List[Tuple[str, str]]] = None
    if isinstance(raw_edits, list):
        parsed_edits: List[Tuple[str, str]] = []
        for item in raw_edits:
            if not isinstance(item, dict):
                return DispatchOutcome(False, "Некорректный элемент в edits (ожидается объект).")
            parsed_edits.append((str(item.get("search", "")), str(item.get("replace", ""))))
        edits = parsed_edits
    start_ln: Optional[int] = None
    end_ln: Optional[int] = None
    if args.get("start_line") is not None or args.get("end_line") is not None:
        try:
            start_ln = int(args["start_line"])
            end_ln = int(args["end_line"])
        except (KeyError, TypeError, ValueError):
            return DispatchOutcome(False, "Некорректные аргументы start_line/end_line для правки по диапазону строк.")
    ok, out = patch_file(
        loop.root,
        rel,
        str(args.get("search", "")),
        str(args.get("replace", "")),
        edits=edits,
        start_line=start_ln,
        end_line=end_ln,
        max_checkpoints=loop.config.project.max_checkpoints,
    )
    diff_text = ""
    modified = None
    if ok:
        modified = norm
        if old_text is not None:
            diff_text = compute_diff(old_text, loop._snapshot_text(rel) or "", modified)
        loop._invalidate_file_cache(state, modified)
        if state is not None and target is not None:
            sig = loop._file_sig(target)
            if sig is not None:
                with loop._state_lock:
                    state.file_read_versions[modified] = sig
    elif state is not None and known_sig is None:
        out += "\nПодсказка: сначала прочитайте актуальный текст файла через read_file."
    return DispatchOutcome(ok, out, modified_path=modified, diff_text=diff_text)


def _handle_move_file(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    src_rel = str(args.get("path", ""))
    dst_rel = str(args.get("to", ""))
    ok, out = move_file(loop.root, src_rel, dst_rel, max_checkpoints=loop.config.project.max_checkpoints)
    modified = None
    if ok:
        src_norm = loop._norm_rel(src_rel)
        dst_norm = loop._norm_rel(dst_rel)
        loop._invalidate_file_cache(state, src_norm)
        loop._invalidate_file_cache(state, dst_norm)
        modified = dst_norm
    return DispatchOutcome(ok, out, modified_path=modified)


def _handle_delete_file(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    rel = str(args.get("path", ""))
    old_text = loop._snapshot_text(rel) or ""
    ok, out = delete_file(loop.root, rel, max_checkpoints=loop.config.project.max_checkpoints)
    diff_text = ""
    modified = None
    if ok:
        modified = loop._norm_rel(rel)
        diff_text = compute_diff(old_text, "", modified)
        loop._invalidate_file_cache(state, modified)
    return DispatchOutcome(ok, out, modified_path=modified, diff_text=diff_text)


def _handle_grep(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out = grep(
        loop.root,
        str(args.get("pattern", "")),
        file_glob=args.get("file_glob"),
        ignore_case=bool(args.get("ignore_case", False)),
        ignore_dirs=loop.config.project.ignore_dirs,
        ignore_files=loop.config.project.ignore_files,
    )
    return DispatchOutcome(ok, out)


def _handle_run_command(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    cmd_str = str(args.get("command", "")).strip()
    if loop._is_plan_mode(state):
        allowed_plan = not SHELL_META.search(cmd_str) and any(
            cmd_str == p or cmd_str.startswith(p + " ") for p in PLAN_SAFE_COMMANDS
        )
        if not allowed_plan:
            return DispatchOutcome(False, f"Режим /plan (read-only): команда '{cmd_str}' недоступна.")
    is_safe_cmd = not SHELL_META.search(cmd_str) and any(
        cmd_str == p or cmd_str.startswith(p + " ") for p in PLAN_SAFE_COMMANDS
    )
    pre_changed = set(GitDetector.get_changed_files(loop.root) or []) if (state is not None and not is_safe_cmd) else set()
    ok, out = ExecutionRunner.run_streaming(
        cmd_str,
        loop.root,
        on_line=lambda line: loop._emit("cmd_line", line),
        timeout=loop.config.project.command_timeout,
        extra_prefixes=loop.config.project.safe_command_prefixes,
        denied_patterns=loop.config.project.denied_command_patterns,
        auto_confirm=eff_auto,
        confirm_fn=loop.confirm_fn,
        cancel_event=loop._active_cancel_event,
    )
    if state is not None and not is_safe_cmd:
        post_changed = set(GitDetector.get_changed_files(loop.root) or [])
        newly_touched = sorted(post_changed - pre_changed)
        if newly_touched:
            with loop._state_lock:
                for rel_f in newly_touched:
                    loop._invalidate_file_cache(state, rel_f)
                    if rel_f not in state.modified_files:
                        state.modified_files.append(rel_f)
    return DispatchOutcome(ok, out)


def _handle_update_plan(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    raw_items = args.get("items")
    if not isinstance(raw_items, list):
        return DispatchOutcome(False, "Ожидается массив items.")
    cleaned: List[Dict[str, str]] = []
    for it in raw_items[:30]:
        if isinstance(it, dict) and str(it.get("text", "")).strip():
            st_val = str(it.get("status", "pending")).lower()
            if st_val not in ("pending", "in_progress", "done"):
                st_val = "pending"
            cleaned.append({"text": str(it["text"]).strip(), "status": st_val})
    had_plan = bool(state is not None and state.plan_items)
    if state is not None:
        with loop._state_lock:
            state.plan_items = cleaned
    formatted = loop._format_plan_items(cleaned) or "(план пуст)"
    done_count = sum(1 for it in cleaned if it.get("status") == "done")
    total_count = len(cleaned)
    all_done = total_count > 0 and done_count == total_count
    if not had_plan or all_done or total_count == 0:
        loop._emit("plan", formatted)
    else:
        active = next((it for it in cleaned if it.get("status") == "in_progress"), None)
        if active is None:
            active = next((it for it in cleaned if it.get("status") == "pending"), cleaned[-1])
        icons = {"done": "[x]", "in_progress": "[~]", "pending": "[ ]"}
        icon = icons.get(active.get("status", "pending"), "[ ]")
        loop._emit("plan", f"✓ План {done_count}/{total_count}: {icon} {active.get('text', '')}")
    return DispatchOutcome(True, f"План обновлён ({len(cleaned)} шагов):\n{formatted}")


def _handle_enable_toolset(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    cat = str(args.get("category", "") or "").strip().lower()
    if cat not in DEFERRED_TOOLSETS:
        avail = ", ".join(sorted(DEFERRED_TOOLSETS))
        return DispatchOutcome(False, f"Неизвестная категория '{cat}'. Доступны: {avail}")
    if state is not None:
        with loop._state_lock:
            state.enabled_toolsets.add(cat)
    names = ", ".join(sorted(DEFERRED_TOOLSETS[cat]))
    return DispatchOutcome(True, f"Набор инструментов '{cat}' подключён: {names}")


def _handle_check_file(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    with loop._lsp_lock:
        lsp_ok, diags, status = loop.lsp.check_file(str(args.get("path", "")))
    out = f"{status}\n" + "\n".join(d.format() for d in diags[:30]) if diags else status
    return DispatchOutcome(lsp_ok, out)


def _handle_find_loc(method_name: str) -> ToolHandler:
    def _fn(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
        try:
            ln = int(args.get("line", 1))
            col = int(args.get("column", 1))
        except (TypeError, ValueError):
            return DispatchOutcome(False, "Некорректные аргументы line/column.")
        with loop._lsp_lock:
            ok, out = getattr(loop.lsp, method_name)(str(args.get("path", "")), ln, col)
        return DispatchOutcome(ok, out)
    return _fn


def _handle_web_fetch(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out = web_fetch(
        str(args.get("url", "")),
        allow_local_net=loop.config.project.allow_local_net,
        max_chars=int(args.get("max_chars", 24000) or 24000),
    )
    if ok and state is not None:
        with loop._state_lock:
            state.untrusted_external = True
        loop._emit("taint", "1")
    return DispatchOutcome(ok, out)


def _handle_web_search(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out = web_search(
        str(args.get("query", "")),
        provider=loop.config.project.search_provider,
        limit=int(args.get("limit", 5) or 5),
        search_url=loop.config.project.search_url,
    )
    if ok and state is not None:
        with loop._state_lock:
            state.untrusted_external = True
        loop._emit("taint", "1")
    return DispatchOutcome(ok, out)


def _handle_http_request(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out, is_ext = http_request(
        str(args.get("method", "GET")),
        str(args.get("url", "")),
        headers=args.get("headers") if isinstance(args.get("headers"), dict) else None,
        json_body=args.get("json_body"),
        body=str(args["body"]) if args.get("body") is not None else None,
        allow_local_net=True,
        auto_confirm=eff_auto,
        confirm_fn=loop.confirm_fn,
    )
    if ok and is_ext and state is not None:
        with loop._state_lock:
            state.untrusted_external = True
        loop._emit("taint", "1")
    return DispatchOutcome(ok, out)


def _taint_if_ok(loop: "AgentLoop", state: Optional["AgentState"], ok: bool, out: str) -> DispatchOutcome:
    if ok and state is not None:
        with loop._state_lock:
            state.untrusted_external = True
        loop._emit("taint", "1")
    return DispatchOutcome(ok, out)


def _handle_gh_issue(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        num = int(args.get("number", 0))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный номер issue/PR.")
    ok, out = gh_issue(
        num,
        kind=str(args.get("kind", "issue") or "issue"),
        repo=str(args.get("repo", "") or ""),
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_pr(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        num = int(args.get("number", 0))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный номер PR.")
    ok, out = gh_pr(
        num,
        repo=str(args.get("repo", "") or ""),
        include_diff=bool(args.get("include_diff", True)),
        include_reviews=bool(args.get("include_reviews", True)),
        include_checks=bool(args.get("include_checks", True)),
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_run(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    raw_id = args.get("run_id")
    try:
        rid = int(raw_id) if raw_id is not None else None
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный run_id.")
    ok, out = gh_run(
        run_id=rid,
        branch=str(args.get("branch", "") or ""),
        failed_only=bool(args.get("failed_only", True)),
        repo=str(args.get("repo", "") or ""),
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_list(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        lim = int(args.get("limit", 15) or 15)
    except (TypeError, ValueError):
        lim = 15
    ok, out = gh_list(
        kind=str(args.get("kind", "issue") or "issue"),
        state=str(args.get("state", "open") or "open"),
        label=str(args.get("label", "") or ""),
        limit=lim,
        repo=str(args.get("repo", "") or ""),
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_search(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        lim = int(args.get("limit", 10) or 10)
    except (TypeError, ValueError):
        lim = 10
    ok, out = gh_search(
        str(args.get("query", "") or ""),
        scope=str(args.get("scope", "issues") or "issues"),
        repo=str(args.get("repo", "") or ""),
        limit=lim,
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_blob(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out = gh_blob(
        str(args.get("path", "") or ""),
        repo=str(args.get("repo", "") or ""),
        ref=str(args.get("ref", "HEAD") or "HEAD"),
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_alerts(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        lim = int(args.get("limit", 15) or 15)
    except (TypeError, ValueError):
        lim = 15
    ok, out = gh_alerts(
        kind=str(args.get("kind", "dependabot") or "dependabot"),
        state=str(args.get("state", "open") or "open"),
        repo=str(args.get("repo", "") or ""),
        limit=lim,
        root=loop.root,
    )
    return _taint_if_ok(loop, state, ok, out)


def _handle_gh_create_pr(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out = gh_create_pr(
        str(args.get("title", "") or ""),
        body=str(args.get("body", "") or ""),
        base=str(args.get("base", "") or ""),
        head=str(args.get("head", "") or ""),
        draft=bool(args.get("draft", True)),
        repo=str(args.get("repo", "") or ""),
        root=loop.root,
        confirm_fn=loop.confirm_fn,
        attribution=loop.config.attribution,
    )
    return DispatchOutcome(ok, out)


def _handle_gh_comment(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        num = int(args.get("number", 0))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный номер issue/PR.")
    ok, out = gh_comment(
        num,
        str(args.get("body", "") or ""),
        kind=str(args.get("kind", "issue") or "issue"),
        repo=str(args.get("repo", "") or ""),
        root=loop.root,
        confirm_fn=loop.confirm_fn,
    )
    return DispatchOutcome(ok, out)


def _handle_gh_post_review(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        num = int(args.get("number", 0))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный номер PR.")
    ok, out = gh_post_review(
        num,
        str(args.get("body", "") or ""),
        event=str(args.get("event", "COMMENT") or "COMMENT"),
        comments=args.get("comments") if isinstance(args.get("comments"), list) else None,
        repo=str(args.get("repo", "") or ""),
        root=loop.root,
        confirm_fn=loop.confirm_fn,
    )
    return DispatchOutcome(ok, out)


def _handle_screen_capture(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out, b64 = screen_capture(
        loop.root,
        save_path=str(args.get("path", "") or ""),
        access_level=loop.access_level,
    )
    imgs = [{"mime_type": "image/png", "data": b64}] if (ok and b64) else []
    return DispatchOutcome(ok, out, images=imgs)


def _build_default_handlers() -> Dict[str, ToolHandler]:
    return {
        "read_file": _handle_read_file,
        "read_files": _handle_read_files,
        "replace_symbol": _handle_replace_symbol,
        "get_skeleton": _handle_get_skeleton,
        "write_file": _handle_write_file,
        "apply_patch": _handle_apply_patch,
        "move_file": _handle_move_file,
        "delete_file": _handle_delete_file,
        "grep": _handle_grep,
        "run_command": _handle_run_command,
        "update_plan": _handle_update_plan,
        "enable_toolset": _handle_enable_toolset,
        "git_status": lambda l, a, s, i, ea: DispatchOutcome(*GitDetector.get_status_summary(l.root)),
        "git_diff": lambda l, a, s, i, ea: DispatchOutcome(*GitDetector.get_diff(l.root, path=str(a.get("path", "") or ""), staged=bool(a.get("staged", False)))),
        "git_log": lambda l, a, s, i, ea: DispatchOutcome(*GitDetector.get_log(l.root, count=int(a.get("count", 10)) if str(a.get("count", "")).lstrip("-").isdigit() else 10, path=str(a.get("path", "") or ""))),
        "get_symbols": lambda l, a, s, i, ea: _lsp_symbols(l, a),
        "find_definition": _handle_find_loc("find_definition"),
        "find_references": _handle_find_loc("find_references"),
        "check_file": _handle_check_file,
        "ask_user": _handle_ask_user,
        "get_map": _handle_get_map,
        "find_files": lambda l, a, s, i, ea: DispatchOutcome(*find_files(l.root, pattern=str(a.get("pattern", "*") or "*"), sub_path=str(a.get("path", "") or ""), ignore_dirs=l.config.project.ignore_dirs, ignore_files=l.config.project.ignore_files)),
        "add_note": _handle_add_note,
        "load_skill": _handle_load_skill,
        "run_subagent": _handle_run_subagent,
        "web_fetch": _handle_web_fetch,
        "web_search": _handle_web_search,
        "http_request": _handle_http_request,
        "port_probe": _handle_port_probe,
        "listening_ports": lambda l, a, s, i, ea: DispatchOutcome(*listening_ports(str(a.get("filter", "") or ""))),
        "download_file": lambda l, a, s, i, ea: DispatchOutcome(*download_file(str(a.get("url", "")), str(a.get("path", "")), l.root, expected_sha256=str(a.get("sha256", "") or ""), allow_local_net=l.config.project.allow_local_net, auto_confirm=ea, confirm_fn=l.confirm_fn)),
        "gh_issue": _handle_gh_issue,
"gh_pr": _handle_gh_pr,
"gh_run": _handle_gh_run,
"gh_list": _handle_gh_list,
"gh_search": _handle_gh_search,
"gh_blob": _handle_gh_blob,
"gh_alerts": _handle_gh_alerts,
"gh_create_pr": _handle_gh_create_pr,
"gh_comment": _handle_gh_comment,
"gh_post_review": _handle_gh_post_review,
        "ssh_exec": lambda l, a, s, i, ea: DispatchOutcome(*ssh_exec(str(a.get("host", "")), str(a.get("command", "")), l.root, denied_patterns=l.config.project.denied_command_patterns, auto_confirm=ea, confirm_fn=l.confirm_fn, access_level=l.access_level)),
        "system_info": lambda l, a, s, i, ea: DispatchOutcome(*system_info(l.root)),
        "process_list": lambda l, a, s, i, ea: DispatchOutcome(*process_list(str(a.get("filter", "") or ""))),
        "process_kill": _handle_process_kill,
        "service_control": _handle_service_control,
        "start_background": lambda l, a, s, i, ea: DispatchOutcome(*l.bg_tasks.start_background(str(a.get("command", "")), l.root, extra_prefixes=l.config.project.safe_command_prefixes, denied_patterns=l.config.project.denied_command_patterns, auto_confirm=ea, confirm_fn=l.confirm_fn, access_level=l.access_level)),
        "task_output": _handle_task_output,
        "stop_task": lambda l, a, s, i, ea: DispatchOutcome(*l.bg_tasks.stop_task(str(a.get("task_id", "")), l.root, access_level=l.access_level)),
        "clipboard_read": lambda l, a, s, i, ea: DispatchOutcome(*clipboard_read()),
        "clipboard_write": lambda l, a, s, i, ea: DispatchOutcome(*clipboard_write(str(a.get("text", "")))),
        "open_target": lambda l, a, s, i, ea: DispatchOutcome(*open_target(str(a.get("target", "")), l.root, access_level=l.access_level, auto_confirm=ea, confirm_fn=l.confirm_fn)),
        "desktop_notify": lambda l, a, s, i, ea: DispatchOutcome(*desktop_notify(str(a.get("title", "vazir")), str(a.get("message", "")))),
        "screen_capture": _handle_screen_capture,
        "ui_tree": lambda l, a, s, i, ea: DispatchOutcome(*ui_tree(str(a.get("window_title", "") or ""), access_level=l.access_level)),
        "mouse_click": _handle_mouse_click,
        "key_type": _handle_key_type,
    }


def _lsp_symbols(loop: "AgentLoop", args: Dict[str, Any]) -> DispatchOutcome:
    with loop._lsp_lock:
        ok, out = loop.lsp.get_symbols(str(args.get("path", "")))
    return DispatchOutcome(ok, out)


def _handle_ask_user(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    question = str(args.get("question", "")).strip()
    raw_opts = args.get("options") or []
    options = [str(o) for o in raw_opts if str(o).strip()] if isinstance(raw_opts, list) else []
    if not question:
        return DispatchOutcome(False, "Пустой вопрос.")
    if loop.ask_fn is None:
        return DispatchOutcome(False, "Интерактивный ввод ask_user недоступен в этом режиме.")
    answer = loop.ask_fn(question, options)
    return DispatchOutcome(True, answer or "(пользователь оставил ответ пустым)")


def _handle_get_map(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    all_files = bool(args.get("all_files", False))
    sub_path = str(args.get("path", "") or "")
    try:
        depth = int(args.get("depth", 0))
    except (TypeError, ValueError):
        depth = 0
    entries, hidden = collect_files(
        loop.root,
        all_files=all_files,
        ignore_dirs=loop.config.project.ignore_dirs,
        ignore_files=loop.config.project.ignore_files,
    )
    entries = filter_entries(entries, sub_path)
    out = (
        render_full_map(loop.root, entries, hidden, depth)
        if all_files
        else render_code_map(loop.root, entries, depth=depth)
    )
    return DispatchOutcome(True, out)


def _handle_add_note(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    note = " ".join(str(args.get("text", "")).split())
    if not note:
        return DispatchOutcome(False, "Пустая заметка.")
    # auto_confirm намеренно не учитывается: заметка попадает во все следующие системные промпты
    if loop.confirm_fn is None or not loop.confirm_fn(f"{_NOTE_PREFIX} {note}"):
        return DispatchOutcome(False, "Пользователь не подтвердил заметку, она не записана.")
    ok, out = add_note(loop.root, note)
    return DispatchOutcome(ok, out)


def _handle_load_skill(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    req = str(args.get("name", "")).strip()
    skill = loop.extensions.skills.get(req)
    if skill is None:
        low = req.lower()
        skill = next((s for k, s in loop.extensions.skills.items() if k.lower() == low), None)
    if skill is None:
        avail_names = ", ".join(sorted(loop.extensions.skills)) or "(нет установленных навыков)"
        return DispatchOutcome(False, f"Навык '{req}' не найден. Доступные: {avail_names}")
    body = skill.load_body()
    if skill.allowed_tools:
        body += f"\n\n[allowed-tools: {', '.join(skill.allowed_tools)}]"
    return DispatchOutcome(True, body)


def _handle_run_subagent(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    ok, out, _ = run_subagent_task(loop, args, state)
    return DispatchOutcome(ok, out)


def _handle_port_probe(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        p_num = int(args.get("port", 0))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный номер порта.")
    ok, out = port_probe(str(args.get("host", "")), p_num, check_tls=bool(args.get("check_tls", False)))
    return DispatchOutcome(ok, out)


def _handle_process_kill(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        pid = int(args.get("pid", -1))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректный PID.")
    ok, out = process_kill(
        pid,
        loop.root,
        access_level=loop.access_level,
        auto_confirm=eff_auto,
        confirm_fn=loop.confirm_fn,
    )
    return DispatchOutcome(ok, out)


def _handle_service_control(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    svc_action = str(args.get("action", "status") or "status")
    if loop._is_plan_mode(state) and svc_action.strip().lower() != "status":
        return DispatchOutcome(False, "Режим /plan (read-only): изменение состояния служб отключено.")
    ok, out = service_control(
        str(args.get("name", "")),
        svc_action,
        loop.root,
        access_level=loop.access_level,
        auto_confirm=eff_auto,
        confirm_fn=loop.confirm_fn,
    )
    return DispatchOutcome(ok, out)


def _handle_task_output(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        tail = int(args.get("tail", 80) or 80)
    except (TypeError, ValueError):
        tail = 80
    ok, out = loop.bg_tasks.task_output(str(args.get("task_id", "")), tail=tail)
    return DispatchOutcome(ok, out)


def _handle_mouse_click(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    try:
        mx, my = int(args.get("x", 0)), int(args.get("y", 0))
    except (TypeError, ValueError):
        return DispatchOutcome(False, "Некорректные координаты x/y.")
    ok, out = mouse_click(
        mx,
        my,
        loop.root,
        button=str(args.get("button", "left") or "left"),
        double=bool(args.get("double", False)),
        access_level=loop.access_level,
        auto_confirm=eff_auto,
        confirm_fn=loop.confirm_fn,
    )
    return DispatchOutcome(ok, out)


def _handle_key_type(loop: "AgentLoop", args: Dict[str, Any], state: Optional["AgentState"], step_idx: int, eff_auto: bool) -> DispatchOutcome:
    hk = args.get("hotkey")
    ok, out = key_type(
        str(args.get("text", "") or ""),
        loop.root,
        hotkey=[str(k) for k in hk] if isinstance(hk, list) else None,
        access_level=loop.access_level,
        auto_confirm=eff_auto,
        confirm_fn=loop.confirm_fn,
    )
    return DispatchOutcome(ok, out)


TOOL_HANDLERS: Dict[str, ToolHandler] = _build_default_handlers()


def register_tool(name: str, handler: ToolHandler) -> None:
    TOOL_HANDLERS[name] = handler


def dispatch_registered_tool(
    loop: "AgentLoop",
    call: "ToolCall",
    *,
    state: Optional["AgentState"] = None,
    step_idx: int = 0,
    eff_auto: bool = False,
) -> DispatchOutcome:
    args = call.arguments if isinstance(call.arguments, dict) else {}
    name = call.name
    if state is not None and name in TOOL_TO_TOOLSET:
        with loop._state_lock:
            state.enabled_toolsets.add(TOOL_TO_TOOLSET[name])

    handler = TOOL_HANDLERS.get(name)
    if handler is not None:
        outcome = handler(loop, args, state, step_idx, eff_auto)
    elif loop.mcp.has_tool(name):
        if loop._is_plan_mode(state) and not loop.mcp.is_read_only_tool(name):
            outcome = DispatchOutcome(False, "Режим /plan (read-only): изменяющий MCP-инструмент отключён.")
        else:
            ok, out = loop.mcp.call_tool(
                name,
                args,
                auto_confirm=eff_auto,
                confirm_fn=loop.confirm_fn,
            )
            outcome = DispatchOutcome(ok, out)
    else:
        outcome = DispatchOutcome(False, f"Неизвестный инструмент: {name}")

    if name in _REDACT_TOOLS or name.startswith("mcp_"):
        outcome.output = redact_secrets(outcome.output, root=loop.root)
    return outcome
