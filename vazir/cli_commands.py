"""Обработка slash-команд интерактивного CLI и пользовательских команд."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
from vazir.cli_ui import (
    can_run_settings_tui,
    render_table,
    run_settings_tui,
    settings_tabs_spec,
    show_help,
    show_models_status,
    show_session_history,
)
from vazir.agent.adversarial import run_adversarial_duel
from vazir.agent.subagents import run_subagent_task
from vazir.context.extensions import install_extension, install_skill, remove_extension, remove_skill
from vazir.context.mapper import (
    GitDetector,
    build_changed_summary,
    collect_files,
    render_code_map,
    render_full_map,
)
from vazir.context.notes import add_note, load_notes
from vazir.core.config import (
    ACCESS_LEVELS,
    MODEL_SELECTION_MODES,
    PROMPT_MODES,
    THINKING_LEVELS,
    VazirConfig,
    access_level_label,
    discover_ollama_models,
    load_config,
    merge_ollama_models,
    normalize_access_level,
    save_models_config,
)
from vazir.core.doctor import format_doctor_report, run_doctor
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside
from vazir.core.setup_wizard import refresh_provider_models, run_cli_setup_wizard
from vazir.core.sessions import (
    SessionManager,
    SessionRecord,
    extract_user_prompt_text,
    session_to_html,
    session_to_markdown,
    session_to_state,
    state_to_session,
)
from vazir.core.settings_service import (
    apply_setting as _core_apply_setting,
    parse_bool_arg,
)
from vazir.tools.fs import grep, read_file
from vazir.tools.lsp import LSPManager
from vazir.tools.mcp import import_external_mcp_configs
from vazir.tools.runner import ExecutionRunner
from vazir.tools.system import clipboard_write
from vazir.ui import VazirUI

try:
    from rich import box
    from rich.panel import Panel
    from rich.text import Text

    _HAS_RICH = True
except ImportError:
    _HAS_RICH = False


def _discover_ollama(base_url: Optional[str], *, timeout: float) -> List[str]:
    cli_mod = sys.modules.get("vazir.cli")
    fn = getattr(cli_mod, "discover_ollama_models", discover_ollama_models) if cli_mod else discover_ollama_models
    return fn(base_url, timeout=timeout)


def sync_ui_custom_commands(ui: VazirUI, loop: AgentLoop) -> None:
    items = [
        (f"/{name}", cmd.description)
        for name, cmd in sorted(loop.extensions.commands.items())
    ]
    ui.set_custom_commands(items)


def resolve_custom_command(line: str, loop: AgentLoop) -> Optional[str]:
    """Если slash-команда объявлена в .vazir/.claude/.gemini/commands, возвращает развёрнутый промпт."""
    cmd, _, arg = line.partition(" ")
    name = cmd.lstrip("/").strip()
    if not name:
        return None
    spec = loop.extensions.commands.get(name)
    if spec is None:
        return None
    return spec.render(arg.strip())


def apply_setting(
    key: str,
    val: str,
    cfg: VazirConfig,
    router: ModelRouter,
    loop: AgentLoop,
    state: Optional[AgentState],
    ui: VazirUI,
    *,
    persist: bool = False,
) -> Tuple[bool, str]:
    return _core_apply_setting(
        key, val, cfg, router, loop, state, on_ui_change=ui.configure, persist=persist
    )


def resolve_session_record(mgr: SessionManager, query: str) -> Optional[SessionRecord]:
    items = mgr.list_sessions()
    if not items:
        return None
    target_id = query.strip()
    if target_id.isdigit():
        idx_num = int(target_id)
        if 1 <= idx_num <= len(items):
            return items[idx_num - 1]
    rec = mgr.load(target_id)
    if rec is not None:
        return rec
    matches = [item for item in items if item.id.startswith(target_id) or item.id.endswith(target_id)]
    return matches[0] if len(matches) == 1 else None


def _handle_retry_command(
    loop: AgentLoop,
    state: Optional[AgentState],
    ui: VazirUI,
) -> None:
    if state is None:
        ui.show_warning("Нет активной сессии для /retry.")
        return
    last_user_idx: Optional[int] = None
    last_prompt = ""
    for idx in range(len(state.messages) - 1, 0, -1):
        m = state.messages[idx]
        if m.role == "user":
            cleaned = extract_user_prompt_text(m.content)
            if cleaned and not cleaned.startswith("Verification failed.") and not m.content.startswith("[Сводка ранних шагов"):
                last_user_idx = idx
                last_prompt = cleaned
                break
    if last_user_idx is None or not last_prompt:
        ui.show_warning("В истории нет пользовательского запроса для повтора.")
        return

    if state.undo_stack:
        ok_u, msg_u = loop.undo_last_task(state)
        if ok_u:
            ui.show_info(msg_u)
    del state.messages[last_user_idx:]
    state.read_cache.clear()
    state.file_read_versions.clear()
    ui.show_info(f"Повтор запроса: {last_prompt[:80]}")
    try:
        answer, _ = loop.run(last_prompt, state=state)
        ui.show_answer(answer, already_streamed=True)
        ui.show_stats(
            state.last_steps,
            state.last_input_tokens,
            state.last_output_tokens,
            state.last_cost_usd,
            state.last_model,
            cached_tok=state.last_cached_tokens,
            thinking_tok=state.last_thinking_tokens,
        )
    except RouterError as e:
        ui.end_stream()
        ui.show_error(str(e))


def _handle_commit_command(
    root: Path,
    router: ModelRouter,
    ui: VazirUI,
    *,
    auto_confirm: bool = False,
    cfg: Optional[VazirConfig] = None,
) -> None:
    ok, diff_out = GitDetector.get_diff(root, staged=True)
    if not ok:
        ui.show_error(diff_out)
        return
    if diff_out == "Изменений (diff) нет.":
        ui.show_warning("Нет staged-изменений. Выполните `git add <files>` перед /commit.")
        return

    candidates = router.fast_models() or router.available_models()
    if not candidates:
        ui.show_error("Нет доступных моделей для генерации сообщения коммита.")
        return
    msgs = [
        LLMMessage(
            role="system",
            content="Generate a concise single-line git commit message (Conventional Commits style, <= 72 chars). Output ONLY the message, no quotes or markdown.",
        ),
        LLMMessage(role="user", content=diff_out[:8000]),
    ]
    commit_msg = ""
    for cfg_m in candidates:
        try:
            resp = router._call_provider(cfg_m, msgs, None, thinking_override="off")
            raw = resp.content.strip().strip("`").strip('"').strip("'")
            first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
            if first_line:
                commit_msg = first_line[:120]
                break
        except Exception:
            continue
    if not commit_msg:
        ui.show_error("Не удалось сгенерировать сообщение коммита.")
        return

    ui.show_info(f"Предложенный commit message:\n  {commit_msg}")
    if not auto_confirm and not ui.confirm_command(f'git commit -m "{commit_msg}"'):
        ui.show_info("Коммит отменён.")
        return
    from vazir.core.config import AttributionConfig
    from vazir.tools.git_commit_helper import commit_with_attribution

    eff_attr = cfg.attribution if cfg is not None else AttributionConfig()
    ok_c, out_txt, _ = commit_with_attribution(root, commit_msg, eff_attr)
    if ok_c:
        ui.show_info(out_txt or f"Коммит создан: {commit_msg}")
    else:
        ui.show_error(out_txt or "git commit завершился с ошибкой")


def handle_slash_command(
    line: str,
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    loop: AgentLoop,
    state: Optional[AgentState],
    ui: VazirUI,
    *,
    auto_confirm: bool = False,
    session_ref: Optional[dict[str, Optional[SessionRecord]]] = None,
    persist_model: bool = False,
) -> bool:
    """Обрабатывает slash-команду; возвращает False при запросе выхода."""
    cmd, _, arg = line.partition(" ")
    arg = arg.strip()

    if cmd in ("/exit", "/quit"):
        return False
    if cmd == "/help":
        show_help(ui)
    elif cmd == "/map":
        entries, _ = collect_files(
            root,
            all_files=False,
            ignore_dirs=cfg.project.ignore_dirs,
            ignore_files=cfg.project.ignore_files,
            max_files=500,
            on_info=ui.show_info,
        )
        ui.show_info(render_code_map(root, entries))
    elif cmd == "/tree":
        depth = 0
        if arg:
            if not arg.isdigit():
                ui.show_warning("Использование: /tree [depth]")
                return True
            depth = int(arg)
        entries, hidden = collect_files(
            root,
            all_files=True,
            ignore_dirs=cfg.project.ignore_dirs,
            ignore_files=cfg.project.ignore_files,
            on_info=ui.show_info,
        )
        ui.show_info(render_full_map(root, entries, hidden, depth))
    elif cmd == "/changed":
        ok, text = build_changed_summary(root)
        (ui.show_info if ok else ui.show_error)(text)
    elif cmd == "/diff":
        ok, out = GitDetector.get_diff(root, path=arg)
        if ok and out.lstrip().startswith(("diff --git", "--- ")):
            ui.show_diff(out)
        else:
            (ui.show_info if ok else ui.show_error)(out)
    elif cmd == "/read":
        parts = arg.split()
        if not parts or (len(parts) > 1 and not parts[1].isdigit()) or (len(parts) > 2 and not parts[2].isdigit()):
            ui.show_warning("Использование: /read <path> [start_line] [end_line]")
            return True
        start = int(parts[1]) if len(parts) > 1 else 1
        end = int(parts[2]) if len(parts) > 2 else None
        ok, out = read_file(root, parts[0], start, end)
        if ok:
            lang = Path(parts[0]).suffix.lstrip(".") or "text"
            ui.show_code(out, language=lang, title=parts[0])
        else:
            ui.show_error(out)
    elif cmd == "/grep":
        if not arg:
            ui.show_warning("Использование: /grep <pattern>")
            return True
        ok, out = grep(root, arg, ignore_dirs=cfg.project.ignore_dirs)
        (ui.show_info if ok else ui.show_error)(out)
    elif cmd == "/notes":
        ui.show_info(load_notes(root) or "(заметок пока нет)")
    elif cmd == "/note":
        if not arg:
            ui.show_warning("Использование: /note <text>")
            return True
        ok, msg = add_note(root, arg)
        (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/checkpoints":
        cps = SafetyManager.list_checkpoints(root)
        if not cps:
            ui.show_info("Чекпоинтов нет.")
        elif arg:
            cp = None
            if arg.isdigit() and 1 <= int(arg) <= len(cps):
                cp = cps[int(arg) - 1]
            else:
                cp = next((c for c in cps if c["id"] == arg or str(c["id"]).endswith(arg)), None)
            if cp is None:
                ui.show_warning(f"Чекпоинт '{arg}' не найден.")
                return True
            f_rows = [
                [str(item.get("path", "")), str(item.get("action", "restore"))]
                for item in (cp.get("files") or [])
            ] or [["(пустой снимок)", "—"]]
            title = f"Чекпоинт {cp['id']}" + (f" · {cp['label']}" if cp.get("label") else "")
            render_table(ui, title, [("Файл", "bold cyan"), ("Действие при откате", "")], f_rows)
        else:
            rows = [[str(cp["id"]), f"{len(cp['files'])} files", cp["label"] or "—"] for cp in cps]
            render_table(ui, "Чекпоинты", [("ID", "bold cyan"), ("Файлы", "dim"), ("Метка", "")], rows)
    elif cmd == "/undo":
        if arg:
            ok, msg = SafetyManager.restore_file(root, arg)
            if ok and state is not None:
                state.read_cache.clear()
                state.file_read_versions.clear()
            (ui.show_info if ok else ui.show_warning)(msg)
        elif state is None:
            ui.show_warning("Нет задач агента для отката.")
        else:
            ok, msg = loop.undo_last_task(state)
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/retry":
        _handle_retry_command(loop, state, ui)
    elif cmd in ("/resume-turn", "/continue-turn"):
        if state is None or not any(m.role == "user" for m in state.messages):
            ui.show_warning("Нет прерванной задачи для продолжения.")
            return True
        loop._sanitize_tool_pairs(state.messages)
        if state.messages and state.messages[-1].role == "assistant" and state.messages[-1].tool_calls:
            for tc in state.messages[-1].tool_calls:
                state.messages.append(
                    LLMMessage(role="tool", tool_call_id=tc.id, name=tc.name, content="[interrupted]")
                )
        ui.show_info("Продолжаю прерванный ход с места остановки...")
        try:
            answer, _ = loop.run(
                "[RESUME] Продолжи выполнение текущей задачи ровно с места остановки. Не повторяй уже успешно выполненные шаги.",
                state=state,
            )
            ui.show_answer(answer, already_streamed=True)
            ui.show_stats(
                state.last_steps,
                state.last_input_tokens,
                state.last_output_tokens,
                state.last_cost_usd,
                state.last_model,
                cached_tok=state.last_cached_tokens,
                thinking_tok=state.last_thinking_tokens,
            )
        except RouterError as e:
            ui.end_stream()
            ui.show_error(str(e))
    elif cmd == "/commit":
        _handle_commit_command(root, router, ui, auto_confirm=auto_confirm, cfg=cfg)
    elif cmd == "/release-notes":
        tag = arg.strip()
        if not tag:
            res_t = subprocess.run(
                ["git", "describe", "--tags", "--abbrev=0"],
                cwd=root, capture_output=True, encoding="utf-8", errors="replace",
            )
            tag = (res_t.stdout or "").strip() if res_t.returncode == 0 else ""
        rev_spec = f"{tag}..HEAD" if tag else "HEAD~20..HEAD"
        res_log = subprocess.run(
            ["git", "log", "--oneline", "--no-merges", rev_spec],
            cwd=root, capture_output=True, encoding="utf-8", errors="replace",
        )
        commits_txt = (res_log.stdout or "").strip()
        if not commits_txt:
            ui.show_info("Новых коммитов для release notes не найдено.")
            return True
        candidates = router.fast_models() or router.available_models()
        if not candidates:
            ui.show_info(commits_txt)
            return True
        msgs = [
            LLMMessage(
                role="system",
                content="Summarize these git commits into concise Markdown Release Notes grouped by Features, Fixes, and Other.",
            ),
            LLMMessage(role="user", content=f"Since: {tag or 'recent'}\n\n{commits_txt[:10000]}"),
        ]
        notes_out = ""
        for cfg_m in candidates:
            try:
                resp = router._call_provider(cfg_m, msgs, None, thinking_override="off")
                if resp.content.strip():
                    notes_out = resp.content.strip()
                    break
            except Exception:
                continue
        ui.show_answer(notes_out or commits_txt, already_streamed=False)
    elif cmd == "/restore":
        parts = arg.split(maxsplit=1) if arg else []
        if not parts:
            ui.show_warning("Использование: /restore <path> [checkpoint_id]")
            return True
        ok, msg = SafetyManager.restore_file(root, parts[0], parts[1] if len(parts) > 1 else None)
        if ok and state is not None:
            state.read_cache.clear()
            state.file_read_versions.clear()
        (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/rewind":
        parts = arg.split(maxsplit=1) if arg else []
        if len(parts) == 2:
            ok, msg = SafetyManager.restore_file(root, parts[1], parts[0])
            if ok and state is not None:
                state.read_cache.clear()
                state.file_read_versions.clear()
        elif len(parts) == 1:
            ok, msg = SafetyManager.rewind_to(root, parts[0])
            if ok and state is not None:
                state.read_cache.clear()
                state.file_read_versions.clear()
        else:
            ok, msg = SafetyManager.rollback(root)
            if ok and state is not None:
                state.read_cache.clear()
                state.file_read_versions.clear()
        (ui.show_info if ok else ui.show_error)(msg)
    elif cmd == "/exec":
        if not arg:
            ui.show_warning("Использование: /exec <cmd>")
            return True
        ok, out = ExecutionRunner.run_streaming(
            arg,
            root,
            on_line=lambda ln: ui.show_event("cmd_line", ln),
            timeout=cfg.project.command_timeout,
            extra_prefixes=cfg.project.safe_command_prefixes,
            denied_patterns=cfg.project.denied_command_patterns,
            auto_confirm=auto_confirm,
            confirm_fn=ui.confirm_command,
        )
        (ui.show_info if ok else ui.show_error)(out)
    elif cmd == "/doctor":
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        tags = _discover_ollama(ollama_cfg.base_url if ollama_cfg else None, timeout=0.8)
        if tags and merge_ollama_models(cfg, tags, base_url=ollama_cfg.base_url if ollama_cfg else None):
            router.models = list(cfg.models)
        checks = run_doctor(root, cfg, router, lsp, ping=arg.lower() in ("--ping", "ping"))
        ui.show_info(format_doctor_report(checks))
    elif cmd == "/plan":
        if not arg:
            cur = bool(loop.plan_mode or (state is not None and state.plan_mode))
            ui.show_info(f"Режим /plan (read-only): {'on' if cur else 'off'}")
        elif arg.lower() in ("on", "1", "true", "да"):
            loop.plan_mode = True
            if state is not None:
                state.plan_mode = True
                loop.refresh_system_prompt(state)
            ui.show_info("Режим /plan включён (изменение файлов и опасные команды отключены).")
        elif arg.lower() in ("off", "0", "false", "нет"):
            loop.plan_mode = False
            if state is not None:
                state.plan_mode = False
                loop.refresh_system_prompt(state)
            ui.show_info("Режим /plan выключен (правки снова разрешены).")
        else:
            ui.show_warning("Использование: /plan [on|off]")
    elif cmd == "/think":
        if not arg:
            ui.show_info(
                f"Глубина рассуждений (/think): {router.thinking_level} "
                f"(доступны: {', '.join(THINKING_LEVELS)})"
            )
        else:
            ok, msg = router.set_thinking_level(arg)
            if ok:
                cfg.thinking_level = router.thinking_level
                if state is not None:
                    state.thinking_level = router.thinking_level
                if persist_model:
                    save_models_config(cfg)
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/compact":
        if state is None:
            ui.show_warning("Нет активной сессии для сжатия.")
        else:
            ok, msg = loop.compact_history(state)
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/confirm-edits":
        if not arg:
            ui.show_info(f"Подтверждение правок (--confirm-edits): {'on' if loop.confirm_edits else 'off'}")
        elif arg.lower() in ("on", "1", "true", "да"):
            loop.confirm_edits = True
            cfg.project.confirm_edits = True
            ui.show_info("Подтверждение правок включено.")
        elif arg.lower() in ("off", "0", "false", "нет"):
            loop.confirm_edits = False
            cfg.project.confirm_edits = False
            ui.show_info("Подтверждение правок отключено.")
        else:
            ui.show_warning("Использование: /confirm-edits [on|off]")
    elif cmd == "/access":
        if not arg:
            ui.show_info(
                f"Уровень доступа (/access): {access_level_label(loop.access_level).lower()} "
                "(доступны: workspace, inspect, full)"
            )
        else:
            lvl = normalize_access_level(arg)
            if lvl is None or lvl not in ACCESS_LEVELS:
                ui.show_warning(f"Неизвестный уровень '{arg}'. Доступны: workspace, inspect, full")
                return True
            if lvl == "full-control" and loop.access_level != "full-control" and not auto_confirm:
                if not ui.confirm_command("Повысить уровень доступа до FULL (процессы, службы, GUI)?"):
                    ui.show_info("Повышение доступа отменено.")
                    return True
            loop.access_level = lvl
            cfg.project.access_level = lvl
            if state is not None:
                loop.refresh_system_prompt(state)
            ui.show_info(f"Уровень доступа: {access_level_label(lvl)}")
    elif cmd == "/setup":
        ok_wiz, updated_cfg = run_cli_setup_wizard(root, ui, cfg=cfg, force=True)
        if ok_wiz:
            router.models = list(updated_cfg.models)
            router.set_selection_mode(updated_cfg.selection_mode)
            router.set_thinking_level(updated_cfg.thinking_level)
            loop.access_level = updated_cfg.project.access_level
            loop.confirm_edits = updated_cfg.project.confirm_edits
            ui.configure(updated_cfg.ui)
            if state is not None:
                loop.refresh_system_prompt(state)
    elif cmd == "/models":
        if arg.lower() == "refresh":
            ref = refresh_provider_models(cfg, persist=persist_model, timeout=3.0)
            if ref["added_cloud"]:
                ui.show_info(f"Обнаружено новых облачных моделей: {ref['added_cloud']}")
            if ref["added_ollama"]:
                ui.show_info(f"Обнаружено новых моделей Ollama: {ref['added_ollama']}")
            router.models = list(cfg.models)
        else:
            ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
            tags = _discover_ollama(ollama_cfg.base_url if ollama_cfg else None, timeout=0.5)
            if tags and merge_ollama_models(cfg, tags, base_url=ollama_cfg.base_url if ollama_cfg else None):
                router.models = list(cfg.models)
        show_models_status(ui, router)
    elif cmd == "/model":
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        tags = _discover_ollama(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4)
        if tags and merge_ollama_models(cfg, tags, base_url=ollama_cfg.base_url if ollama_cfg else None):
            router.models = list(cfg.models)
        ready_rows, _ = router.model_table_data()
        if not arg:
            ready_rows = show_models_status(ui, router)
            if ready_rows and sys.stdin.isatty():
                try:
                    choice = ui.prompt_input("Номер или имя модели (Enter — отмена): ")
                except (EOFError, KeyboardInterrupt):
                    choice = ""
                if choice:
                    target_arg = choice
                    if choice.isdigit():
                        idx_num = int(choice)
                        if 1 <= idx_num <= len(ready_rows):
                            target_arg = ready_rows[idx_num - 1]["name"]
                    ok, msg = router.select_model(target_arg)
                    if ok:
                        cfg.selection_mode = router.selection_mode
                        cfg.active_model = router.active_model
                        if persist_model:
                            save_models_config(cfg)
                    (ui.show_info if ok else ui.show_warning)(msg)
        else:
            target_arg = arg
            if arg.isdigit():
                idx_num = int(arg)
                if 1 <= idx_num <= len(ready_rows):
                    target_arg = ready_rows[idx_num - 1]["name"]
            ok, msg = router.select_model(target_arg)
            if ok:
                cfg.selection_mode = router.selection_mode
                cfg.active_model = router.active_model
                if persist_model:
                    save_models_config(cfg)
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/mode":
        if not arg:
            ui.show_info(
                f"Текущий режим моделей: {router.selection_mode} (доступны: {', '.join(MODEL_SELECTION_MODES)})"
            )
        else:
            ok, msg = router.set_selection_mode(arg)
            if ok:
                cfg.selection_mode = router.selection_mode
                cfg.active_model = router.active_model
                if persist_model:
                    save_models_config(cfg)
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/fallback":
        if not arg:
            ui.show_info(f"Переключение на резервные модели (fallback): {'on' if router.allow_fallback else 'off'}")
        else:
            b = parse_bool_arg(arg)
            if b is None:
                ui.show_warning("Использование: /fallback [on|off]")
                return True
            router.allow_fallback = b
            cfg.allow_fallback = b
            if persist_model:
                save_models_config(cfg)
            ui.show_info(f"Fallback каскада моделей: {'on' if b else 'off'}")
    elif cmd == "/settings":
        if arg:
            parts = arg.split(None, 1)
            if len(parts) < 2:
                ui.show_warning("Использование: /settings [key value]")
                return True
            ok_s, msg_s = apply_setting(
                parts[0], parts[1], cfg, router, loop, state, ui, persist=persist_model
            )
            (ui.show_info if ok_s else ui.show_warning)(msg_s)
            return True
        if can_run_settings_tui(ui):
            run_settings_tui(
                lambda: settings_tabs_spec(cfg, router, loop.confirm_edits),
                lambda k, v: apply_setting(k, v, cfg, router, loop, state, ui, persist=persist_model),
            )
            return True
        tabs = settings_tabs_spec(cfg, router, loop.confirm_edits)
        flat_rows = [
            [idx, f"[{t_name}] {k}", v, desc]
            for t_name, items in tabs
            for idx, k, v, desc in items
        ]
        render_table(
            ui,
            "Настройки vazir (/settings)",
            [("#", "dim"), ("Параметр", "bold cyan"), ("Значение", "green"), ("Описание", "")],
            flat_rows,
        )
        if sys.stdin.isatty():
            by_idx = {idx: k for _, items in tabs for idx, k, _, _ in items}
            while True:
                try:
                    entry = ui.prompt_input("Параметр=значение или № значение (Enter — закрыть): ")
                except (EOFError, KeyboardInterrupt):
                    break
                if not entry:
                    break
                if "=" in entry:
                    raw_k, _, raw_v = entry.partition("=")
                else:
                    parts_in = entry.split(None, 1)
                    if len(parts_in) < 2:
                        ui.show_warning("Формат: <ключ>=<значение> или <№> <значение>")
                        continue
                    raw_k, raw_v = parts_in[0], parts_in[1]
                resolved_k = by_idx.get(raw_k.strip(), raw_k.strip())
                ok_s, msg_s = apply_setting(
                    resolved_k, raw_v.strip(), cfg, router, loop, state, ui, persist=persist_model
                )
                (ui.show_info if ok_s else ui.show_warning)(msg_s)
    elif cmd == "/prompt":
        if not arg or arg == "show":
            mode = state.prompt_mode if state and state.prompt_mode else cfg.prompts.active_prompt
            prompt_text = loop._build_system_prompt(state)
            if _HAS_RICH and ui.console is not None:
                ui.console.print(
                    Panel(
                        Text(prompt_text),
                        title=f"Системный промпт ({mode})",
                        title_align="left",
                        border_style="magenta",
                        box=box.ROUNDED,
                        padding=(0, 1),
                    )
                )
            else:
                ui.show_info(f"Активный системный промпт: {mode}")
                ui.show_info(prompt_text)
        elif arg.lower() in PROMPT_MODES:
            mode = arg.lower()
            cfg.prompts.active_prompt = mode
            if state is not None:
                state.prompt_mode = mode
                loop.refresh_system_prompt(state)
            if mode == "custom" and not cfg.prompts.custom_prompt.strip():
                ui.show_warning("Включён режим custom, но custom_prompt пуст (отправляется базовый CLI-промпт).")
            else:
                label = "базовый CLI + пользовательский" if mode == "custom" else "только базовый CLI"
                ui.show_info(f"Системный промпт: {label}")
        else:
            cfg.prompts.custom_prompt = arg
            cfg.prompts.active_prompt = "custom"
            if state is not None:
                state.prompt_mode = "custom"
                loop.refresh_system_prompt(state)
            ui.show_info("Пользовательский системный промпт обновлён и активирован.")
    elif cmd == "/config":
        rows = [[key, str(path)] for key, path in sorted(cfg.config_files.items())]
        if cfg.source_path:
            rows.append(["project", str(cfg.source_path)])
        if not rows:
            ui.show_info("Конфигурационные файлы: (используются встроенные настройки)")
        else:
            render_table(ui, "Конфигурационные файлы", [("Раздел", "bold cyan"), ("Путь", "")], rows)
    elif cmd in ("/sessions", "/session") and not (cmd == "/session" and arg):
        mgr = SessionManager(root)
        items = mgr.list_sessions()
        active_id = session_ref["record"].id if session_ref and session_ref.get("record") is not None else ""
        if not items:
            ui.show_info("Сохранённых сессий нет.")
        else:
            rows = [
                [
                    str(idx),
                    ("▸ " if rec.id == active_id else "") + rec.id,
                    rec.title or "Новая сессия",
                    f"{len(rec.messages)} msgs",
                    f"${getattr(rec, 'total_cost_usd', 0.0):.4f}",
                ]
                for idx, rec in enumerate(items, 1)
            ]
            render_table(
                ui,
                "Сохранённые сессии",
                [("#", "dim"), ("ID", "bold cyan"), ("Заголовок", ""), ("История", "dim"), ("Стоимость", "green")],
                rows,
            )
    elif cmd == "/new":
        if state is not None:
            state.messages = [LLMMessage(role="system", content=loop._build_system_prompt(state))]
            state.steps.clear()
            state.modified_files.clear()
            state.undo_stack.clear()
            state.undo_files.clear()
            state.read_cache.clear()
            state.file_read_versions.clear()
            state.plan_items.clear()
            state.total_cost_usd = 0.0
            state.total_input_tokens = 0
            state.total_output_tokens = 0
            state.total_cached_tokens = 0
            state.total_thinking_tokens = 0
            state.cost_by_model.clear()
            state.total_steps = 0
            state.last_steps = 0
            state.last_input_tokens = 0
            state.last_output_tokens = 0
            state.last_cached_tokens = 0
            state.last_thinking_tokens = 0
            state.last_cost_usd = 0.0
            state.last_model = ""
        rec = SessionManager(root).create_session(
            title=arg or "Новая сессия",
            selection_mode=router.selection_mode,
            active_model=router.active_model,
            prompt_mode=cfg.prompts.active_prompt,
        )
        if session_ref is not None:
            session_ref["record"] = rec
        ui.show_info(f"Создана новая сессия: {rec.id}")
    elif cmd in ("/load", "/session"):
        mgr = SessionManager(root)
        items = mgr.list_sessions()
        target_id = arg
        if not target_id:
            if not items:
                ui.show_info("Сохранённых сессий нет.")
                return True
            active_id = session_ref["record"].id if session_ref and session_ref.get("record") is not None else ""
            rows = [
                [
                    str(idx),
                    ("▸ " if item.id == active_id else "") + item.id,
                    item.title or "Новая сессия",
                    f"{len(item.messages)} msgs",
                    f"${getattr(item, 'total_cost_usd', 0.0):.4f}",
                ]
                for idx, item in enumerate(items, 1)
            ]
            render_table(
                ui,
                "Сохранённые сессии",
                [("#", "dim"), ("ID", "bold cyan"), ("Заголовок", ""), ("История", "dim"), ("Стоимость", "green")],
                rows,
            )
            if not sys.stdin.isatty():
                return True
            try:
                target_id = ui.prompt_input("Номер или ID сессии (Enter — отмена): ")
            except (EOFError, KeyboardInterrupt):
                return True
            if not target_id:
                return True
        rec = resolve_session_record(mgr, target_id)
        if rec is None:
            ui.show_warning(f"Сессия '{target_id}' не найдена.")
            return True
        if rec.active_model:
            router.select_model(rec.active_model)
        elif rec.selection_mode:
            router.set_selection_mode(rec.selection_mode)
        cfg.selection_mode = router.selection_mode
        cfg.active_model = router.active_model
        if rec.prompt_mode in PROMPT_MODES:
            cfg.prompts.active_prompt = rec.prompt_mode
        if state is not None:
            loaded = session_to_state(rec, loop._build_system_prompt())
            state.messages = loaded.messages
            state.steps.clear()
            state.read_cache.clear()
            state.file_read_versions.clear()
            state.modified_files = loaded.modified_files
            state.undo_stack = loaded.undo_stack
            state.undo_files = loaded.undo_files
            state.prompt_mode = loaded.prompt_mode
            state.thinking_level = loaded.thinking_level
            state.plan_mode = loaded.plan_mode
            state.plan_items = loaded.plan_items
            state.total_cost_usd = loaded.total_cost_usd
            state.total_input_tokens = loaded.total_input_tokens
            state.total_output_tokens = loaded.total_output_tokens
            state.total_cached_tokens = loaded.total_cached_tokens
            state.total_thinking_tokens = loaded.total_thinking_tokens
            state.cost_by_model = dict(loaded.cost_by_model)
            state.total_steps = loaded.total_steps
            loop.plan_mode = loaded.plan_mode
            if loaded.thinking_level in THINKING_LEVELS:
                router.set_thinking_level(loaded.thinking_level)
                cfg.thinking_level = loaded.thinking_level
            loop.refresh_system_prompt(state)
        if rec.title.endswith("/") and state is not None:
            first_u = next((m.content for m in state.messages if m.role == "user" and m.content.strip()), "")
            cleaned = extract_user_prompt_text(first_u)
            first_ln = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")
            if first_ln:
                rec.title = (first_ln[:32] + "...") if len(first_ln) > 32 else first_ln
                mgr.save(rec)
        if session_ref is not None:
            session_ref["record"] = rec
        ui.show_info(f"Загружена сессия {rec.id}: {rec.title}")
        show_session_history(ui, state, limit=8)
    elif cmd == "/delete":
        if not arg:
            ui.show_warning("Использование: /delete <id|№>")
            return True
        mgr = SessionManager(root)
        rec = resolve_session_record(mgr, arg)
        if rec is None:
            ui.show_warning(f"Сессия '{arg}' не найдена.")
            return True
        if mgr.delete(rec.id):
            if session_ref is not None and session_ref.get("record") is not None and session_ref["record"].id == rec.id:
                session_ref["record"] = None
            ui.show_info(f"Сессия удалена: {rec.id} ({rec.title})")
        else:
            ui.show_warning(f"Не удалось удалить сессию {rec.id}.")
    elif cmd == "/export":
        if state is None:
            ui.show_warning("Нет активной сессии для экспорта.")
            return True
        parts = arg.split(maxsplit=1) if arg else []
        fmt = parts[0].lower() if parts else "md"
        if fmt not in ("md", "json", "html"):
            ui.show_warning("Использование: /export [md|json|html] [path]")
            return True
        cur_rec = session_ref.get("record") if session_ref else None
        rec_copy = SessionRecord(
            id=cur_rec.id if cur_rec is not None else time.strftime("%Y%m%d_%H%M%S"),
            title=cur_rec.title if cur_rec is not None else "Сессия",
            created_at=cur_rec.created_at if cur_rec is not None else "",
            updated_at=cur_rec.updated_at if cur_rec is not None else "",
            workspace_path=str(root),
            workspace_name=root.name,
        )
        state_to_session(rec_copy, state, router, cfg)
        default_name = f"vazir_session_{rec_copy.id}.{fmt}"
        out_rel = parts[1].strip() if len(parts) > 1 else default_name
        out_path = resolve_inside(root, out_rel)
        if out_path is None:
            ui.show_warning(f"Недопустимый путь экспорта: {out_rel}")
            return True
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "json":
            payload = {
                "id": rec_copy.id,
                "title": rec_copy.title,
                "created_at": rec_copy.created_at,
                "updated_at": rec_copy.updated_at,
                "workspace_path": rec_copy.workspace_path,
                "active_model": rec_copy.active_model,
                "selection_mode": rec_copy.selection_mode,
                "total_steps": rec_copy.total_steps,
                "total_input_tokens": rec_copy.total_input_tokens,
                "total_output_tokens": rec_copy.total_output_tokens,
                "total_cached_tokens": rec_copy.total_cached_tokens,
                "total_thinking_tokens": rec_copy.total_thinking_tokens,
                "total_cost_usd": rec_copy.total_cost_usd,
                "cost_by_model": rec_copy.cost_by_model,
                "modified_files": rec_copy.modified_files,
                "messages": rec_copy.messages,
            }
            out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        elif fmt == "html":
            out_path.write_text(session_to_html(rec_copy), encoding="utf-8")
        else:
            out_path.write_text(session_to_markdown(rec_copy), encoding="utf-8")
        ui.show_info(f"Сессия экспортирована: {out_path.relative_to(root).as_posix()}")
    elif cmd == "/history":
        if arg.lower() == "all":
            show_session_history(ui, state, limit=None)
        elif arg.isdigit():
            show_session_history(ui, state, limit=max(1, int(arg)))
        else:
            show_session_history(ui, state, limit=12)
    elif cmd == "/copy":
        if state is None:
            ui.show_warning("Нет активной сессии для копирования.")
            return True
        last_answer = next(
            (m.content for m in reversed(state.messages) if m.role == "assistant" and m.content.strip()),
            "",
        )
        if not last_answer:
            ui.show_warning("В сессии пока нет ответа модели для копирования.")
            return True
        ok_c, msg_c = clipboard_write(last_answer)
        (ui.show_info if ok_c else ui.show_warning)(msg_c)
    elif cmd == "/tasks":
        parts = arg.split(maxsplit=1) if arg else []
        sub = parts[0].lower() if parts else ""
        if sub == "stop":
            if len(parts) < 2 or not parts[1].strip():
                ui.show_warning("Использование: /tasks stop <id>")
                return True
            ok_t, msg_t = loop.bg_tasks.stop_task(parts[1].strip(), root, access_level=loop.access_level)
            (ui.show_info if ok_t else ui.show_warning)(msg_t)
        elif sub == "logs":
            if len(parts) < 2 or not parts[1].strip():
                ui.show_warning("Использование: /tasks logs <id>")
                return True
            ok_t, out_t = loop.bg_tasks.task_output(parts[1].strip())
            (ui.show_info if ok_t else ui.show_warning)(out_t)
        else:
            tasks = loop.bg_tasks.list_tasks()
            if not tasks:
                ui.show_info("Активных фоновых задач нет.")
            else:
                rows = [
                    [
                        str(t["id"]),
                        str(t["status"]),
                        str(t["pid"]),
                        f"{t['uptime_sec']:.1f}s",
                        str(t["command"])[:60],
                    ]
                    for t in tasks
                ]
                render_table(
                    ui,
                    "Фоновые задачи (/tasks stop <id> · /tasks logs <id>)",
                    [("ID", "bold cyan"), ("Статус", "green"), ("PID", "dim"), ("Время", "dim"), ("Команда", "")],
                    rows,
                )
    elif cmd == "/split":
        from vazir.backlog import split_task_to_tickets

        if not arg:
            ui.show_warning("Использование: /split <описание большой задачи или путь к файлу>")
            return True
        raw_spec = arg
        cand_p = resolve_inside(root, arg)
        if cand_p is not None and cand_p.is_file():
            try:
                raw_spec = cand_p.read_text(encoding="utf-8-sig")
            except OSError:
                pass
        ok_sp, _, msg_sp = split_task_to_tickets(root, router, ui, raw_spec)
        if not ok_sp:
            ui.show_warning(msg_sp)
    elif cmd == "/remote":
        from vazir.core.security import redact_secrets
        from vazir.tools.net import load_ssh_profiles, save_ssh_profile, ssh_exec

        parts = arg.split(maxsplit=3) if arg else []
        sub = parts[0].lower() if parts else "list"
        if sub in ("list", "ls") and len(parts) <= 1:
            profs = load_ssh_profiles(root)
            if not profs:
                ui.show_info("SSH-профили не настроены (.vazir/hosts.json). Добавить: /remote add <name> <user@host> [port]")
            else:
                rows = [
                    [
                        p["name"],
                        f"{p['user']}@{p['host']}" if p.get("user") else p["host"],
                        str(p["port"]),
                        p.get("source", ""),
                        p.get("description", ""),
                    ]
                    for _, p in sorted(profs.items())
                ]
                render_table(
                    ui,
                    "SSH-профили (.vazir/hosts.json)",
                    [("Имя", "bold cyan"), ("Адрес", ""), ("Порт", "dim"), ("Источник", "dim"), ("Описание", "")],
                    rows,
                )
        elif sub == "add":
            if len(parts) < 3:
                ui.show_warning("Использование: /remote add <name> <user@host> [port]")
                return True
            port_num = 22
            if len(parts) >= 4 and parts[3].isdigit():
                port_num = int(parts[3])
            ok_sv, msg_sv, _ = save_ssh_profile(root, parts[1], parts[2], port=port_num)
            (ui.show_info if ok_sv else ui.show_warning)(msg_sv)
        else:
            if sub == "run":
                if len(parts) < 3:
                    ui.show_warning("Использование: /remote run <name> <command>")
                    return True
                host_name = parts[1]
                cmd_txt = " ".join(parts[2:])
            else:
                if len(parts) < 2:
                    ui.show_warning("Использование: /remote <name> <command>")
                    return True
                host_name = parts[0]
                _, _, cmd_txt = arg.partition(" ")
            ok_ssh, out_ssh = ssh_exec(
                host_name,
                cmd_txt.strip(),
                root,
                denied_patterns=cfg.project.denied_command_patterns,
                auto_confirm=auto_confirm,
                confirm_fn=ui.confirm_command,
                access_level=loop.access_level,
            )
            out_clean = redact_secrets(out_ssh, root=root)
            (ui.show_info if ok_ssh else ui.show_error)(out_clean)
    elif cmd == "/untaint":
# --- remote handler ---
        if state is None:
            ui.show_warning("Нет активной сессии.")
            return True
        if not state.untrusted_external:
            ui.show_info("Флаг [TAINT] не активен.")
        else:
            state.untrusted_external = False
            ui.show_event("taint", "0")
            ui.show_warning(
                "Флаг [TAINT] сброшен вручную. Будьте осторожны: в контексте всё ещё могут быть данные из непроверенных внешних источников."
            )
    elif cmd == "/web":
        port = 8765
        if arg:
            if not arg.isdigit() or not (1 <= int(arg) <= 65535):
                ui.show_warning("Использование: /web [port]")
                return True
            port = int(arg)
        from vazir.web import start_web_server

        sess_mgr_web = SessionManager(root)
        open_sid = ""
        if state is not None and any(m.role == "user" for m in state.messages):
            rec_cur = session_ref.get("record") if session_ref else None
            if rec_cur is None:
                rec_cur = sess_mgr_web.create_session(
                    selection_mode=router.selection_mode,
                    active_model=router.active_model,
                    prompt_mode=state.prompt_mode or cfg.prompts.active_prompt,
                )
                if session_ref is not None:
                    session_ref["record"] = rec_cur
            state_to_session(rec_cur, state, router, cfg)
            sess_mgr_web.save(rec_cur)
            open_sid = rec_cur.id

        prev_callbacks = (
            loop.on_event,
            loop.on_token,
            loop.on_thinking,
            loop.confirm_fn,
            loop.edit_confirm_fn,
        )
        try:
            server, url, _ = start_web_server(
                root,
                cfg,
                router,
                lsp,
                loop,
                state,
                host="127.0.0.1",
                port=port,
                open_browser=False,
                session_ref=session_ref,
                daemon=True,
            )
            if open_sid:
                url = f"{url}&session={open_sid}"
            import webbrowser
            webbrowser.open(url)
            ui.show_info(f"Локальный Web UI запущен с текущей сессией: {url}")
            if sys.stdin.isatty():
                try:
                    choice = ui.prompt_input(
                        "Enter — синхронизировать и вернуться в CLI | b — оставить Web UI в фоне: "
                    ).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    choice = ""
                if choice != "b":
                    server.shutdown()
                    server.server_close()
                    (
                        loop.on_event,
                        loop.on_token,
                        loop.on_thinking,
                        loop.confirm_fn,
                        loop.edit_confirm_fn,
                    ) = prev_callbacks
                    if session_ref is not None and session_ref.get("record") is not None and state is not None:
                        reloaded = sess_mgr_web.load(session_ref["record"].id)
                        if reloaded is not None:
                            loaded_st = session_to_state(reloaded, loop._build_system_prompt())
                            state.messages = loaded_st.messages
                            state.modified_files = loaded_st.modified_files
                            state.undo_stack = loaded_st.undo_stack
                            state.undo_files = loaded_st.undo_files
                            state.total_cost_usd = loaded_st.total_cost_usd
                            state.total_input_tokens = loaded_st.total_input_tokens
                            state.total_output_tokens = loaded_st.total_output_tokens
                            state.total_cached_tokens = loaded_st.total_cached_tokens
                            state.total_thinking_tokens = loaded_st.total_thinking_tokens
                            state.cost_by_model = dict(loaded_st.cost_by_model)
                            state.total_steps = loaded_st.total_steps
                            state.plan_items = loaded_st.plan_items
                            state.plan_mode = loaded_st.plan_mode
                            loop.plan_mode = loaded_st.plan_mode
                            session_ref["record"] = reloaded
                            ui.show_info(f"Сессия {reloaded.id} синхронизирована обратно в CLI ({len(state.messages)} сообщ.).")
        except OSError as exc:
            ui.show_error(f"Не удалось запустить Web UI на порту {port}: {exc}")
    elif cmd == "/cost":
        steps_count = state.total_steps or len(state.steps) if state is not None else 0
        if state is None or (
            steps_count == 0
            and state.total_input_tokens == 0
            and state.total_output_tokens == 0
            and state.total_cost_usd == 0.0
        ):
            ui.show_info("Статистика сессии пока пуста (0 шагов, $0.0000).")
        else:
            in_cell = str(state.total_input_tokens)
            if state.total_cached_tokens > 0:
                in_cell += f" ({state.total_cached_tokens} cache)"
            out_cell = str(state.total_output_tokens)
            if state.total_thinking_tokens > 0:
                out_cell += f" ({state.total_thinking_tokens} think)"
            rows = [[
                str(steps_count),
                in_cell,
                out_cell,
                f"${state.total_cost_usd:.4f}",
            ]]
            render_table(
                ui,
                "Статистика сессии",
                [("Шаги", "bold cyan"), ("Input tok", ""), ("Output tok", ""), ("Стоимость", "green")],
                rows,
            )
            if state.cost_by_model:
                m_rows = [
                    [m_name, f"${m_cost:.4f}"]
                    for m_name, m_cost in sorted(state.cost_by_model.items(), key=lambda kv: -kv[1])
                ]
                render_table(
                    ui,
                    "Стоимость по моделям",
                    [("Модель", "bold cyan"), ("Стоимость", "green")],
                    m_rows,
                )
    elif cmd == "/clear":
        if state is not None:
            state.messages = [LLMMessage(role="system", content=loop._build_system_prompt(state))]
            state.steps.clear()
            state.modified_files.clear()
            state.read_cache.clear()
            state.file_read_versions.clear()
            state.plan_items.clear()
            state.total_cost_usd = 0.0
            state.total_input_tokens = 0
            state.total_output_tokens = 0
            state.total_cached_tokens = 0
            state.total_thinking_tokens = 0
            state.cost_by_model.clear()
            state.total_steps = 0
            state.last_steps = 0
            state.last_input_tokens = 0
            state.last_output_tokens = 0
            state.last_cached_tokens = 0
            state.last_thinking_tokens = 0
            state.last_cost_usd = 0.0
            state.last_model = ""
        ui.show_info("История диалога очищена (стек чекпоинтов /undo сохранён).")
    elif cmd in ("/adversarial", "/duel"):
        adv_state = state if state is not None else AgentState(
            messages=[LLMMessage(role="system", content=loop._build_system_prompt())]
        )
        target_files: List[str] = []
        if arg:
            cand_f = resolve_inside(root, arg)
            if cand_f is None or not cand_f.is_file():
                ui.show_warning(f"Целевой файл не найден: {arg}")
                return True
            target_files = [loop._norm_rel(arg)]
            task_desc = f"Состязательная проверка безопасности и надёжности модуля {target_files[0]}."
        else:
            changed = GitDetector.get_changed_files(root) if GitDetector.is_git_repo(root) else []
            target_files = [
                f for f in (changed or list(adv_state.modified_files))
                if not f.replace("\\", "/").startswith("tests/adversarial/") and "test_redteam_" not in f
            ]
            if not target_files:
                ui.show_warning("Нет незакоммиченных изменений. Укажите целевой файл: /adversarial <path>")
                return True
            last_user = next(
                (
                    extract_user_prompt_text(m.content)
                    for m in reversed(adv_state.messages)
                    if m.role == "user" and extract_user_prompt_text(m.content)
                ),
                "",
            )
            task_desc = last_user or (
                f"Состязательная проверка текущих изменений ({', '.join(target_files[:5])})."
            )
        res_adv = run_adversarial_duel(
            loop,
            task_desc,
            adv_state,
            target_files,
            max_rounds=cfg.project.adversarial_max_rounds,
        )
        if res_adv.ok:
            ui.show_answer(res_adv.summary, already_streamed=False)
        else:
            ui.show_error(res_adv.summary)
    elif cmd in ("/backlog", "/tickets"):
        import shlex
        from vazir.backlog import run_backlog

        try:
            toks = shlex.split(arg) if arg else []
        except ValueError:
            toks = arg.split()
        use_wt = "--worktree" in toks
        adv_flag = "--adversarial" in toks or "-A" in toks
        parallel_n = 1
        ticket_parts: List[str] = []
        idx_t = 0
        while idx_t < len(toks):
            tok = toks[idx_t]
            if tok in ("--worktree", "--adversarial", "-A"):
                idx_t += 1
                continue
            if tok == "--parallel" and idx_t + 1 < len(toks):
                try:
                    parallel_n = max(1, int(toks[idx_t + 1]))
                except ValueError:
                    parallel_n = 1
                idx_t += 2
                continue
            ticket_parts.append(tok)
            idx_t += 1
        target_tkt = " ".join(ticket_parts).strip() or None
        run_backlog(
            root,
            cfg,
            router,
            lsp,
            loop,
            ui,
            use_worktree=use_wt,
            parallel=parallel_n,
            adversarial=adv_flag,
            target_ticket=target_tkt,
            close_resources=False,
        )
    elif cmd == "/review":
        staged_flag = arg.strip().lower() == "staged"
        ok_d, diff_out = GitDetector.get_diff(root, staged=staged_flag)
        if not ok_d:
            ui.show_error(diff_out)
            return True
        if diff_out == "Изменений (diff) нет.":
            ui.show_info("Нет изменений для ревью.")
            return True
        rev_task = (
            f"Проведи независимое код-ревью текущих {'staged ' if staged_flag else ''}изменений. "
            "Изучи git_diff и затронутые файлы, найди баги, крайние случаи и нарушения правил проекта.\n\n"
            f"```diff\n{diff_out[:12000]}\n```"
        )
        ok_r, rev_out, _ = run_subagent_task(loop, {"task": rev_task, "role": "reviewer"}, state)
        if ok_r:
            ui.show_answer(rev_out, already_streamed=False)
        else:
            ui.show_error(rev_out)
    elif cmd == "/skills":
        import shlex

        try:
            toks = shlex.split(arg) if arg else []
        except ValueError:
            toks = arg.split()
        sub_low = toks[0].lower() if toks else ""
        if sub_low in ("add", "install"):
            skill_names: List[str] = []
            list_only = False
            proj_scope = False
            src_parts: List[str] = []
            idx_t = 1
            while idx_t < len(toks):
                tok = toks[idx_t]
                if tok == "--skill" and idx_t + 1 < len(toks):
                    skill_names.extend(x.strip() for x in toks[idx_t + 1].split(",") if x.strip())
                    idx_t += 2
                elif tok.startswith("--skill="):
                    skill_names.extend(x.strip() for x in tok.split("=", 1)[1].split(",") if x.strip())
                    idx_t += 1
                elif tok in ("--project", "-p"):
                    proj_scope = True
                    idx_t += 1
                elif tok == "--list":
                    list_only = True
                    idx_t += 1
                else:
                    src_parts.append(tok)
                    idx_t += 1
            src_str = " ".join(src_parts).strip()
            t_dir = (root / ".vazir" / "skills") if proj_scope else None
            ok_s, msg_s = install_skill(src_str, skill_names=skill_names, target_base=t_dir, list_only=list_only)
            if ok_s and not list_only:
                loop.reload_extensions()
                if state is not None:
                    loop.refresh_system_prompt(state)
            (ui.show_info if ok_s else ui.show_warning)(msg_s)
        elif sub_low in ("remove", "rm", "uninstall"):
            proj_scope = "--project" in toks or "-p" in toks
            rest_names = [t for t in toks[1:] if t not in ("--project", "-p")]
            t_dir = (root / ".vazir" / "skills") if proj_scope else None
            ok_s, msg_s = remove_skill(" ".join(rest_names), target_base=t_dir)
            if ok_s:
                loop.reload_extensions()
                if state is not None:
                    loop.refresh_system_prompt(state)
            (ui.show_info if ok_s else ui.show_warning)(msg_s)
        else:
            skills = loop.extensions.skills
            if not skills:
                ui.show_info(
                    "Навыки (SKILL.md) не найдены. Установка: /skills add <url|owner/repo> [--skill <name>]."
                )
            else:
                rows = [[s.name, s.source, s.description[:72]] for _, s in sorted(skills.items())]
                render_table(ui, "Навыки (Agent Skills)", [("Имя", "bold cyan"), ("Источник", "dim"), ("Описание", "")], rows)
    elif cmd == "/mcp":
        sub, _, _ = arg.partition(" ")
        sub_low = sub.strip().lower()
        if sub_low == "import":
            count, imported, saved = import_external_mcp_configs(root, existing=cfg.mcp_servers)
            if not count:
                ui.show_info("Новых MCP-серверов в ~/.claude.json, ~/.gemini/settings.json, ~/.codex/config.toml не найдено.")
            else:
                reloaded = load_config(root)
                cfg.mcp_servers = reloaded.mcp_servers
                loop.config.mcp_servers = reloaded.mcp_servers
                loop.reload_extensions()
                ui.show_info(f"Импортировано MCP-серверов ({count}): {', '.join(imported)} -> {saved}")
        elif sub_low == "reload":
            reloaded = load_config(root)
            cfg.mcp_servers = reloaded.mcp_servers
            loop.config.mcp_servers = reloaded.mcp_servers
            loop.reload_extensions()
            if state is not None:
                loop.refresh_system_prompt(state)
            loop.mcp.discover_tools(force=True, auto_confirm=auto_confirm, confirm_fn=ui.confirm_command)
            rows = loop.mcp.status_rows()
            if rows:
                render_table(ui, "MCP-серверы", [("Имя", "bold cyan"), ("Тип", ""), ("Источник", "dim"), ("Эндпоинт", "dim"), ("Статус", "green")], rows)
            else:
                ui.show_info("MCP-серверы не настроены.")
        else:
            rows = loop.mcp.status_rows()
            if not rows:
                ui.show_info("MCP-серверы не настроены (.mcp.json, .vazir/mcp.json или /mcp import).")
            else:
                render_table(ui, "MCP-серверы", [("Имя", "bold cyan"), ("Тип", ""), ("Источник", "dim"), ("Эндпоинт", "dim"), ("Статус", "green")], rows)
    elif cmd == "/extensions":
        sub, _, rest = arg.partition(" ")
        sub_low = sub.strip().lower()
        rest = rest.strip()
        if sub_low in ("add", "install"):
            ok, msg = install_extension(rest)
            if ok:
                loop.reload_extensions()
                sync_ui_custom_commands(ui, loop)
                if state is not None:
                    loop.refresh_system_prompt(state)
            (ui.show_info if ok else ui.show_warning)(msg)
        elif sub_low in ("remove", "rm", "uninstall"):
            ok, msg = remove_extension(rest)
            if ok:
                loop.reload_extensions()
                sync_ui_custom_commands(ui, loop)
                if state is not None:
                    loop.refresh_system_prompt(state)
            (ui.show_info if ok else ui.show_warning)(msg)
        elif sub_low == "reload":
            loop.reload_extensions()
            sync_ui_custom_commands(ui, loop)
            if state is not None:
                loop.refresh_system_prompt(state)
            ui.show_info(
                f"Перезагружено: навыков={len(loop.extensions.skills)}, "
                f"команд={len(loop.extensions.commands)}, расширений={len(loop.extensions.extensions)}."
            )
        else:
            exts = loop.extensions.extensions
            cmds = loop.extensions.commands
            if exts:
                rows = [
                    [e.name, e.version, e.source, "on" if e.enabled else "off", e.description[:52]]
                    for e in exts
                ]
                render_table(ui, "Расширения", [("Имя", "bold cyan"), ("Версия", "dim"), ("Источник", "dim"), ("Вкл", ""), ("Описание", "")], rows)
            else:
                ui.show_info("Расширения не установлены (/extensions add <path|git-url>).")
            if cmds:
                c_rows = [[f"/{n}", c.source, c.description[:60]] for n, c in sorted(cmds.items())]
                render_table(ui, "Пользовательские команды", [("Команда", "bold cyan"), ("Источник", "dim"), ("Описание", "")], c_rows)
    elif cmd == "/bench":
        from vazir.bench import BenchmarkRunner
        from vazir.bench.report import format_cli_report

        bench_router = ModelRouter(router.models, active_model=router.active_model, selection_mode=router.selection_mode)
        runner = BenchmarkRunner(cfg, bench_router, root)
        try:
            report = runner.run_suite(
                arg or cfg.bench.suite,
                on_progress=lambda i, n, t: ui.show_info(f"[{i}/{n}] {t}"),
            )
        except ValueError as e:
            ui.show_error(str(e))
            return True
        if report.total_tasks:
            ui.show_info(format_cli_report(report))
        else:
            ui.show_warning(f"Набор '{arg}' пуст или не найден.")
    elif cmd == "/lsp":
        servers = lsp.available_servers()
        if not servers:
            ui.show_info("LSP-серверы не найдены (pyright-langserver, typescript-language-server, rust-analyzer, gopls).")
        else:
            rows = [[lang, " ".join(server_cmd)] for lang, server_cmd in servers.items()]
            render_table(ui, "LSP-серверы", [("Язык", "bold cyan"), ("Команда", "")], rows)
    else:
        expanded = resolve_custom_command(line, loop)
        if expanded is not None:
            try:
                answer, _ = loop.run(expanded, state=state)
                ui.show_answer(answer, already_streamed=True)
            except RouterError as e:
                ui.end_stream()
                ui.show_error(str(e))
        else:
            ui.show_warning(f"Неизвестная команда: {cmd}. Введите /help для списка команд.")
    return True
