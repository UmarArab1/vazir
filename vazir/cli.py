"""Точка входа vazir: интерактивный REPL на rich и автономный одноразовый запуск."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from vazir import __version__
from vazir.agent.adversarial import run_adversarial_duel
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
from vazir.context.mapper import GitDetector
from vazir.cli_commands import (
    apply_setting as _apply_setting,
    handle_slash_command as _handle_slash_command,
    resolve_custom_command,
    resolve_session_record as _resolve_session_record,
    sync_ui_custom_commands as _sync_ui_custom_commands,
)
from vazir.context.extensions import install_skill, load_extensions_registry, remove_skill
from vazir.cli_ui import (
    INTERACTIVE_HELP,
    show_session_history as _show_session_history,
)
from vazir.core.config import (
    ACCESS_LEVELS,
    MODEL_SELECTION_MODES,
    PROMPT_MODES,
    THINKING_LEVELS,
    VazirConfig,
    discover_ollama_models,
    ensure_user_configs,
    load_config,
    merge_ollama_models,
    normalize_access_level,
)
from vazir.core.doctor import format_doctor_report, run_doctor
from vazir.core.safety import SafetyManager
from vazir.core.setup_wizard import is_first_run, mark_setup_done, run_cli_setup_wizard
from vazir.core.updater import perform_self_update, perform_uninstall
from vazir.core.sessions import (
    SessionManager,
    SessionRecord,
    session_to_state,
    state_to_session,
)
from vazir.tools.lsp import LSPManager
from vazir.ui import VazirUI

__all__ = [
    "INTERACTIVE_HELP",
    "_apply_setting",
    "_handle_slash_command",
    "build_parser",
    "main",
    "resolve_custom_command",
    "run_init",
    "run_interactive_tui",
    "run_single_task",
]


def _detect_stack_commands(root: Path) -> Tuple[str, List[str]]:
    cmds: List[str] = []
    stacks: List[str] = []
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file() or (root / "setup.py").is_file() or (root / "tests").is_dir():
        stacks.append("Python")
        cmds.append("pytest -q")
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        stacks.append("Node.js")
        try:
            pkg = json.loads(pkg_json.read_text(encoding='utf-8-sig'))
            test_script = str(((pkg.get("scripts") or {}).get("test")) or "")
            if test_script and "no test specified" not in test_script:
                cmds.append("npm test")
        except (OSError, ValueError):
            pass
    if (root / "go.mod").is_file():
        stacks.append("Go")
        cmds.append("go test ./...")
    if (root / "Cargo.toml").is_file():
        stacks.append("Rust")
        cmds.append("cargo test")
    if (root / "pubspec.yaml").is_file():
        stacks.append("Flutter/Dart")
        cmds.append("flutter test")
    if (root / "pom.xml").is_file():
        stacks.append("Maven")
        cmds.append("mvn test")
    elif (root / "build.gradle").is_file() or (root / "build.gradle.kts").is_file():
        stacks.append("Gradle")
        cmds.append("gradle test")
    return (", ".join(stacks) or "Generic"), list(dict.fromkeys(cmds))


def run_init(root: Path, ui: VazirUI) -> int:
    stack_name, verify_cmds = _detect_stack_commands(root)
    created: List[str] = []
    skipped: List[str] = []

    cfg_path = root / ".vazir.json"
    if cfg_path.exists():
        skipped.append(".vazir.json")
    else:
        payload = {
            "budget": {
                "max_steps": 20,
                "max_cost_usd": 1.0,
                "budget_warn_ratio": 0.8,
            },
            "project": {
                "verification_commands": verify_cmds,
                "auto_lsp_check": True,
                "auto_context_map": True,
                "notes_enabled": True,
            },
        }
        cfg_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        created.append(".vazir.json")

    rules_path = root / "VAZIR.md"
    if rules_path.exists():
        skipped.append("VAZIR.md")
    else:
        cmds_md = "\n".join(f"- `{c}`" for c in verify_cmds) if verify_cmds else "- (добавьте проверочные команды в `.vazir.json`)"
        rules_path.write_text(
            f"# Правила проекта {root.name}\n\n"
            f"Определённый стек: **{stack_name}**.\n\n"
            f"## Проверка изменений\n{cmds_md}\n\n"
            "## Принципы\n"
            "- Делайте минимальные точечные правки.\n"
            "- Перед завершением запускайте проверки из `verification_commands`.\n",
            encoding="utf-8",
        )
        created.append("VAZIR.md")

    if created:
        ui.show_info(f"Инициализация vazir ({stack_name}): создано {', '.join(created)}")
    if skipped:
        ui.show_info(f"Пропущено (уже существуют): {', '.join(skipped)}")
    return 0


def _should_discover_ollama(cfg: VazirConfig, model: Optional[str]) -> bool:
    """Не тормозит старт опросом Ollama, если пользователь явно выбрал облачную модель/провайдера."""
    target = (model or (cfg.active_model if cfg.selection_mode == "manual" else "") or "").strip().lower()
    if not target:
        return True
    if "ollama" in target:
        return True
    cloud_providers = {"openai", "anthropic", "gemini", "openrouter"}
    if target in cloud_providers:
        return False
    for m in cfg.models:
        if m.provider in cloud_providers and (m.name.lower() == target or m.model.lower() == target):
            return False
    return True


def _create_loop(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    ui: VazirUI,
    *,
    auto_confirm: bool,
    confirm_edits: Optional[bool] = None,
    plan_mode: bool = False,
    access_level: Optional[str] = None,
    close_lsp_on_finish: bool = True,
) -> AgentLoop:
    def _on_event(kind: str, msg: str) -> None:
        if kind == "thinking_start":
            ui.start_thinking()
            return
        if kind == "thinking_end":
            ui.stop_thinking()
            return
        if kind == "thinking_stream_end":
            ui.end_thinking_stream()
            return
        if kind == "stream_end":
            ui.end_stream()
            return
        if kind == "tool_output":
            return
        ui.show_event(kind, msg)

    return AgentLoop(
        root,
        cfg,
        router,
        lsp=lsp,
        on_event=_on_event,
        on_token=ui.stream_token,
        on_thinking=ui.stream_thinking,
        confirm_fn=ui.confirm_command,
        edit_confirm_fn=ui.confirm_edit,
        ask_fn=ui.ask_user,
        auto_confirm=auto_confirm,
        confirm_edits=confirm_edits,
        plan_mode=plan_mode,
        access_level=access_level,
        close_lsp_on_finish=close_lsp_on_finish,
    )


def _init_router(
    cfg: VazirConfig,
    ui: VazirUI,
    *,
    model: Optional[str] = None,
    selection_mode: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> ModelRouter:
    for warning in cfg.warnings:
        ui.show_warning(warning)
    eff_mode = selection_mode or cfg.selection_mode
    eff_fallback = cfg.allow_fallback if allow_fallback is None else allow_fallback
    router = ModelRouter(
        cfg.models,
        active_model=cfg.active_model if not model else None,
        selection_mode=eff_mode,
        allow_fallback=eff_fallback,
        thinking_level=cfg.thinking_level,
        cooldown_sec=cfg.cooldown_sec,
    )
    if model:
        ok, msg = router.select_model(model)
        if not ok:
            ui.show_warning(msg)
    return router


def run_single_task(
    root: Path,
    ui: VazirUI,
    task: str,
    *,
    config_path: Optional[Path] = None,
    auto_confirm: bool = False,
    confirm_edits: Optional[bool] = None,
    plan_mode: bool = False,
    model: Optional[str] = None,
    selection_mode: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
    access_level: Optional[str] = None,
    json_output: bool = False,
    adversarial: Optional[bool] = None,
) -> int:
    """Выполняет одну задачу автономно из CLI и завершается с кодом возврата."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
    ui.configure(cfg.ui)
    if _should_discover_ollama(cfg, model):
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4))
    router = _init_router(cfg, ui, model=model, selection_mode=selection_mode, allow_fallback=allow_fallback)
    lsp = LSPManager(root)
    loop = _create_loop(
        root,
        cfg,
        router,
        lsp,
        ui,
        auto_confirm=auto_confirm,
        confirm_edits=confirm_edits,
        plan_mode=plan_mode,
        access_level=access_level,
    )
    if json_output:
        loop.on_event = None
        loop.on_token = None
        loop.on_thinking = None
    t0 = time.monotonic()
    ui.set_terminal_title("thinking...", project_name=root.name, model_name=router.active_model or "")
    try:
        answer, st = loop.run(task)
        eff_adv = cfg.project.adversarial_mode if adversarial is None else adversarial
        adv_res = None
        if eff_adv and not plan_mode:
            target_files = list(st.modified_files)
            if not target_files and GitDetector.is_git_repo(root):
                target_files = list(GitDetector.get_changed_files(root) or [])
            if target_files:
                adv_res = run_adversarial_duel(
                    loop,
                    task,
                    st,
                    target_files,
                    max_rounds=cfg.project.adversarial_max_rounds,
                )
        exit_code = 0
        if adv_res is not None and not adv_res.ok and adv_res.status == "breached":
            exit_code = 1
        if json_output:
            payload = {
                "ok": exit_code == 0,
                "answer": answer,
                "model": st.last_model,
                "steps": st.last_steps,
                "input_tokens": st.last_input_tokens,
                "output_tokens": st.last_output_tokens,
                "cached_tokens": st.last_cached_tokens,
                "thinking_tokens": st.last_thinking_tokens,
                "cost_usd": round(st.total_cost_usd if adv_res is not None else st.last_cost_usd, 6),
                "modified_files": list(st.modified_files),
            }
            if adv_res is not None:
                payload["adversarial"] = {
                    "ok": adv_res.ok,
                    "status": adv_res.status,
                    "rounds": adv_res.rounds,
                    "vulnerabilities_found": adv_res.vulnerabilities_found,
                    "adversarial_tests_path": adv_res.adversarial_tests_path,
                    "summary": adv_res.summary,
                    "cost_usd": round(adv_res.total_cost_usd, 6),
                }
            print(json.dumps(payload, ensure_ascii=False))
        else:
            ui.show_answer(answer, already_streamed=True)
            if adv_res is not None and adv_res.summary:
                if adv_res.ok:
                    ui.show_info(f"\n{adv_res.summary}")
                else:
                    ui.show_error(f"\n{adv_res.summary}")
            ui.show_stats(
                st.last_steps,
                st.last_input_tokens,
                st.last_output_tokens,
                st.total_cost_usd if adv_res is not None else st.last_cost_usd,
                st.last_model,
                cached_tok=st.last_cached_tokens,
                thinking_tok=st.last_thinking_tokens,
            )
            ui.notify_if_needed(time.monotonic() - t0)
        return exit_code
    except RouterError as e:
        if json_output:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        else:
            ui.end_stream()
            ui.show_error(str(e))
        return 1
    except KeyboardInterrupt:
        if json_output:
            print(json.dumps({"ok": False, "error": "Interrupted"}, ensure_ascii=False))
        else:
            ui.end_stream()
            ui.show_warning("Задача прервана (Ctrl+C).")
        return 130
    finally:
        ui.set_terminal_title("ready", project_name=root.name, model_name=router.active_model or "")


def run_interactive_tui(
    root: Path,
    ui: VazirUI,
    *,
    config_path: Optional[Path] = None,
    auto_confirm: bool = False,
    confirm_edits: Optional[bool] = None,
    plan_mode: bool = False,
    model: Optional[str] = None,
    selection_mode: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
    access_level: Optional[str] = None,
    continue_last: bool = False,
    resume_id: Optional[str] = None,
    adversarial: Optional[bool] = None,
) -> None:
    """Интерактивная сессия vazir поверх автономного агентного цикла."""
    cfg = load_config(root, explicit_path=config_path)
    if adversarial is not None:
        cfg.project.adversarial_mode = adversarial
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
    ui.configure(cfg.ui)
    if _should_discover_ollama(cfg, model):
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4))
    router = _init_router(cfg, ui, model=model, selection_mode=selection_mode, allow_fallback=allow_fallback)
    lsp = LSPManager(root)
    loop = _create_loop(
        root,
        cfg,
        router,
        lsp,
        ui,
        auto_confirm=auto_confirm,
        confirm_edits=confirm_edits,
        plan_mode=plan_mode,
        access_level=access_level,
        close_lsp_on_finish=False,
    )

    _sync_ui_custom_commands(ui, loop)
    cfg_label = str(cfg.source_path or cfg.user_config_path or cfg.config_files.get("cli", "")) or None
    sess_mgr = SessionManager(root)
    sessions_list = sess_mgr.list_sessions()
    session_ref: dict[str, Optional[SessionRecord]] = {"record": None}

    active_model = router.active_model_label()
    ui.show_banner(
        __version__,
        root.name,
        cfg_label,
        model_name=active_model,
        session_count=len(sessions_list),
        prompt_mode=cfg.prompts.active_prompt,
    )
    try:
        if root == Path.home().resolve():
            ui.show_warning("Запуск в домашнем каталоге: для работы с кодом лучше перейти в папку проекта (cd <project>).")
    except OSError:
        pass

    if sys.stdin.isatty() and not ui.force_plain and is_first_run(cfg):
        try:
            ans_setup = ui.prompt_input("Первый запуск: пройти быструю настройку API-ключей и CLI? [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans_setup = "n"
        if ans_setup in ("", "y", "yes", "д", "да"):
            ok_wiz, cfg = run_cli_setup_wizard(root, ui, cfg=cfg, force=False)
            if ok_wiz:
                ui.configure(cfg.ui)
                router.models = list(cfg.models)
                router.set_selection_mode(cfg.selection_mode)
                router.set_thinking_level(cfg.thinking_level)
                loop.access_level = cfg.project.access_level
                loop.confirm_edits = cfg.project.confirm_edits
        else:
            mark_setup_done(True)
            ui.show_info("Пропущено. Запустить мастер настройки можно позже командой /setup или vazir setup.")

    state = AgentState(
        messages=[LLMMessage(role="system", content=loop._build_system_prompt())],
        prompt_mode=cfg.prompts.active_prompt,
    )

    if resume_id or continue_last:
        resumed: Optional[SessionRecord] = None
        if resume_id:
            resumed = _resolve_session_record(sess_mgr, resume_id)
            if resumed is None:
                ui.show_warning(f"Сессия '{resume_id}' не найдена — начата новая.")
        elif sessions_list:
            resumed = sessions_list[0]
        if resumed is not None:
            session_ref["record"] = resumed
            if not model and resumed.active_model:
                router.select_model(resumed.active_model)
            elif not selection_mode and resumed.selection_mode:
                router.set_selection_mode(resumed.selection_mode)
            loaded = session_to_state(resumed, loop._build_system_prompt())
            state = loaded
            if not plan_mode:
                loop.plan_mode = loaded.plan_mode
            if loaded.thinking_level in THINKING_LEVELS:
                router.set_thinking_level(loaded.thinking_level)
            loop.refresh_system_prompt(state)
            ui.show_info(f"Возобновлена сессия {resumed.id}: {resumed.title}")
            _show_session_history(ui, state, limit=6)

    def _complete_cli_arg(cmd_low: str, prefix: str) -> List[Tuple[str, str, str]]:
        pref_low = prefix.lower()
        if cmd_low == "/model":
            rows, _ = router.model_table_data()
            model_counts: dict[str, int] = {}
            for r in rows:
                model_counts[r["model"]] = model_counts.get(r["model"], 0) + 1
            opts: List[Tuple[str, str, str, str]] = [("auto", "auto", "Каскадный автовыбор", "auto")]
            for r in rows:
                insert_val = r["model"] if model_counts.get(r["model"], 0) == 1 else r["name"]
                opts.append((insert_val, r["model"], f"{r['provider']} · {r['tier']}", r["name"]))
            return [
                (val, f"{lbl:<28}", desc)
                for val, lbl, desc, alias in opts
                if not pref_low or pref_low in lbl.lower() or pref_low in alias.lower()
            ]
        if cmd_low in ("/load", "/session", "/delete"):
            items = sess_mgr.list_sessions()
            out: List[Tuple[str, str, str]] = []
            for idx, rec in enumerate(items, 1):
                title_s = rec.title or "Новая сессия"
                if not pref_low or pref_low in rec.id.lower() or pref_low in title_s.lower() or str(idx) == pref_low:
                    out.append((rec.id, f"{idx}. {rec.id}", title_s[:40]))
            return out[:20]
        if cmd_low in ("/rewind", "/checkpoints"):
            cps = SafetyManager.list_checkpoints(root)
            return [
                (cp["id"], cp["id"], cp["label"] or f"{len(cp['files'])} files")
                for cp in reversed(cps)
                if not pref_low or pref_low in cp["id"].lower() or pref_low in (cp["label"] or "").lower()
            ][:20]
        return []

    def _cycle_input_mode() -> None:
        cur_plan = bool(loop.plan_mode or state.plan_mode)
        if not cur_plan and not loop.confirm_edits:
            loop.plan_mode = True
            state.plan_mode = True
        elif cur_plan:
            loop.plan_mode = False
            state.plan_mode = False
            loop.confirm_edits = True
            cfg.project.confirm_edits = True
        else:
            loop.confirm_edits = False
            cfg.project.confirm_edits = False
        loop.refresh_system_prompt(state)
        ui.set_prompt_context(
            project_name=root.name,
            session_title=(session_ref["record"].title if session_ref["record"] is not None else "новая сессия"),
            session_id=(session_ref["record"].id if session_ref["record"] is not None else ""),
            model_name=router.active_model_label() if router.active_model else "auto",
            selection_mode=router.selection_mode,
            confirm_edits=loop.confirm_edits,
            plan_mode=bool(loop.plan_mode or state.plan_mode),
            thinking_level=router.thinking_level,
            prompt_mode=state.prompt_mode or cfg.prompts.active_prompt,
            session_count=len(sess_mgr.list_sessions()),
            access_level=loop.access_level,
            untrusted_external=state.untrusted_external,
            root=root,
        )

    ui.set_arg_completer(_complete_cli_arg)
    ui.set_shift_tab_handler(_cycle_input_mode)

    def _persist_repl_session() -> None:
        rec = session_ref["record"]
        if rec is None:
            rec = sess_mgr.create_session(
                selection_mode=router.selection_mode,
                active_model=router.active_model,
                prompt_mode=state.prompt_mode or cfg.prompts.active_prompt,
            )
            session_ref["record"] = rec
        state_to_session(rec, state, router, cfg)
        sess_mgr.save(rec)

    try:
        while True:
            active_model = router.active_model_label()
            rec_cur = session_ref["record"]
            active_session_title = rec_cur.title if rec_cur is not None else "новая сессия"
            ui.set_prompt_context(
                project_name=root.name,
                session_title=active_session_title,
                session_id=rec_cur.id if rec_cur is not None else "",
                model_name=active_model,
                selection_mode=router.selection_mode,
                confirm_edits=loop.confirm_edits,
                plan_mode=bool(loop.plan_mode or state.plan_mode),
                thinking_level=router.thinking_level,
                prompt_mode=state.prompt_mode or cfg.prompts.active_prompt,
                session_count=len(sess_mgr.list_sessions()),
                access_level=loop.access_level,
                untrusted_external=state.untrusted_external,
                root=root,
            )
            try:
                line = ui.prompt_input("vazir> ")
            except (EOFError, KeyboardInterrupt):
                ui.show_info("\nВыход.")
                return
            if not line:
                continue

            if line.startswith("!"):
                shell_cmd = line[1:].strip()
                if not shell_cmd:
                    ui.show_warning("Использование: !<команда>")
                else:
                    _handle_slash_command(
                        f"/exec {shell_cmd}",
                        root,
                        cfg,
                        router,
                        lsp,
                        loop,
                        state,
                        ui,
                        auto_confirm=auto_confirm,
                        session_ref=session_ref,
                        persist_model=cfg.ui.auto_save_model,
                    )
                continue

            if line.startswith("/"):
                expanded = resolve_custom_command(line, loop)
                if expanded is not None:
                    line = expanded
                else:
                    try:
                        if not _handle_slash_command(
                            line,
                            root,
                            cfg,
                            router,
                            lsp,
                            loop,
                            state,
                            ui,
                            auto_confirm=auto_confirm,
                            session_ref=session_ref,
                            persist_model=cfg.ui.auto_save_model,
                        ):
                            return
                    except KeyboardInterrupt:
                        ui.show_warning("Команда прервана (Ctrl+C).")
                    continue

            t0 = time.monotonic()
            ui.set_terminal_title("thinking...", project_name=root.name, model_name=active_model)
            try:
                prev_mod_count = len(state.modified_files)
                answer, state = loop.run(line, state=state)
                if cfg.project.adversarial_mode and not loop.plan_mode and not state.plan_mode:
                    new_mods = list(state.modified_files[prev_mod_count:])
                    if new_mods:
                        adv_res = run_adversarial_duel(
                            loop,
                            line,
                            state,
                            new_mods,
                            max_rounds=cfg.project.adversarial_max_rounds,
                        )
                        if adv_res.summary:
                            (ui.show_info if adv_res.ok else ui.show_error)(f"\n{adv_res.summary}")
                _persist_repl_session()
                ui.show_answer(answer, already_streamed=True)
                if not answer.strip():
                    ui.show_warning("Модель вернула пустой ответ.")
                ui.show_stats(
                    state.last_steps,
                    state.last_input_tokens,
                    state.last_output_tokens,
                    state.last_cost_usd,
                    state.last_model,
                    cached_tok=state.last_cached_tokens,
                    thinking_tok=state.last_thinking_tokens,
                )
                ui.notify_if_needed(time.monotonic() - t0)
            except KeyboardInterrupt:
                ui.end_stream()
                if any(m.role == "user" for m in state.messages):
                    _persist_repl_session()
                ui.show_warning("Задача прервана (Ctrl+C). Сессия и чекпоинты /undo сохранены.")
            except RouterError as e:
                ui.end_stream()
                ui.show_error(str(e))
            finally:
                ui.set_terminal_title("ready", project_name=root.name, model_name=active_model)
    finally:
        lsp.close_all()
        loop.bg_tasks.stop_all()
        loop.mcp.close_all()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vazir",
        description="vazir — автономный локальный coding-агент с чекпоинтами, LSP и CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  vazir                         запуск интерактивного CLI\n"
            "  vazir setup                   мастер первой настройки API-ключей и CLI\n"
            "  vazir \"добавь тесты\"          одноразовый автономный запуск\n"
            "  vazir doctor --ping           диагностика и проверка ответа моделей\n"
            "  vazir uninstall [--purge]     удаление Vazir CLI\n"
            "  vazir --model qwen --yes      указать модель и автоподтверждение команд"
        ),
    )
    p.add_argument("task", nargs="*", help="Необязательная задача для автономного одноразового запуска")
    p.add_argument("--version", action="version", version=f"vazir {__version__}")
    p.add_argument("--config", type=str, help="Путь к файлу конфигурации (.json/.toml)")
    p.add_argument("--model", type=str, help="Имя, модель или провайдер из конфигурации")
    p.add_argument("--mode", choices=MODEL_SELECTION_MODES, help="Режим автовыбора моделей (auto/primary/fast/manual)")
    p.add_argument("--prompt-mode", choices=PROMPT_MODES, help="Системный промпт (default или custom)")
    p.add_argument("--no-fallback", action="store_true", help="Не переключаться на резервные модели каскада")
    p.add_argument("--yes", "-y", action="store_true", help="Автоматически подтверждать команды вне белого списка")
    p.add_argument("--confirm-edits", action="store_true", help="Запрашивать подтверждение перед каждой правкой файла")
    p.add_argument("--plan", action="store_true", help="Режим планирования / только чтение (без правок файлов)")
    p.add_argument("--access-level", choices=(*ACCESS_LEVELS, "workspace", "inspect", "full"), help="Уровень доступа: workspace / inspect / full (алиасы: repo / host-read / full-control)")
    p.add_argument("--host-control", action="store_true", help="Включить режим full-control для управления ОС и GUI")
    p.add_argument("-c", "--continue", dest="continue_last", action="store_true", help="Продолжить последнюю сессию проекта")
    p.add_argument("--resume", type=str, help="Возобновить сессию по ID или номеру")
    p.add_argument("--json", dest="json_output", action="store_true", help="Машиночитаемый JSON-вывод для одноразового запуска")
    p.add_argument("--ping", action="store_true", help="Проверить доступность моделей реальным запросом (для doctor)")
    p.add_argument("--port", type=int, default=8765, help="Порт для vazir web (по умолчанию 8765)")
    p.add_argument("--host", type=str, default="127.0.0.1", help="Хост для vazir web (по умолчанию 127.0.0.1)")
    p.add_argument("--no-browser", action="store_true", help="Не открывать браузер автоматически для vazir web")
    p.add_argument("--tickets-dir", type=str, default=".ai/tickets", help="Папка с тикетами для vazir backlog")
    p.add_argument("--worktree", action="store_true", help="Изолировать задачи backlog в git worktree")
    p.add_argument("--parallel", type=int, default=1, help="Число параллельных воркеров для vazir backlog")
    p.add_argument("--from-github", action="store_true", help="Импортировать открытые GitHub Issues в backlog")
    p.add_argument("--label", type=str, default="", help="Фильтр label для --from-github")
    p.add_argument("--pr", action="store_true", help="Открывать Draft PR на GitHub после решения тикета backlog")
    p.add_argument("--adversarial", "-A", action="store_true", help="Состязательная верификация Red Team / Blue Team")
    p.add_argument("--skill", action="append", default=[], help="Имя скилла для vazir skills add (можно повторять)")
    p.add_argument("--project", "-p", action="store_true", help="Установить/удалить скилл в .vazir/skills проекта")
    p.add_argument("--list", action="store_true", dest="list_only", help="Показать список скиллов без установки")
    p.add_argument("--purge", action="store_true", help="Удалить пользовательские конфиги и данные (для vazir uninstall)")
    p.add_argument("--plain", action="store_true", help="Отключить rich-оформление (чистый текст)")
    p.add_argument("--suite", type=str, default="", help="Набор задач для vazir bench")
    p.add_argument("--compare", type=str, default="", help="Модели через запятую для vazir bench")
    p.add_argument("--prompt-check", action="store_true", help="Micro-suite регрессии промптов для vazir bench")
    p.add_argument("--dry-run", action="store_true", help="vazir bench без обращения к моделям")
    p.add_argument("--classic", action="store_true", help="Минималистичный inline CLI (режим по умолчанию)")
    return p


def main(argv: Optional[Sequence[str]] = None) -> None:
    # Консоль Windows по умолчанию в cp1251/cp866: без этого эмодзи роняют скрипт.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    try:
        ensure_user_configs()
    except OSError:
        pass

    args = build_parser().parse_args(argv)
    root = Path.cwd().resolve()
    explicit = Path(args.config) if args.config else None
    ui = VazirUI(force_plain=args.plain or args.json_output, enable_history=not args.json_output)

    task_text = " ".join(args.task).strip()
    allow_fallback: Optional[bool] = False if args.no_fallback else None
    confirm_edits: Optional[bool] = True if args.confirm_edits else None
    access_level: Optional[str] = "full-control" if args.host_control else (normalize_access_level(args.access_level) if args.access_level else None)

    if task_text.lower() == "doctor":
        cfg = load_config(root, explicit_path=explicit)
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.8))
        router = _init_router(cfg, ui, model=args.model, selection_mode=args.mode, allow_fallback=allow_fallback)
        checks = run_doctor(root, cfg, router, LSPManager(root), ping=args.ping)
        ui.show_info(format_doctor_report(checks))
        sys.exit(1 if any(c.status == "ERR" for c in checks) else 0)

    if task_text.lower() == "init":
        sys.exit(run_init(root, ui))

    if args.task and args.task[0].lower() == "split":
        from vazir.backlog import split_task_to_tickets

        raw_spec = " ".join(args.task[1:]).strip()
        if not raw_spec and not sys.stdin.isatty():
            raw_spec = sys.stdin.read().strip()
        elif raw_spec and len(args.task) == 2 and Path(raw_spec).is_file():
            try:
                raw_spec = Path(raw_spec).read_text(encoding="utf-8-sig")
            except OSError:
                pass
        cfg = load_config(root, explicit_path=explicit)
        router = _init_router(cfg, ui, model=args.model, selection_mode=args.mode, allow_fallback=allow_fallback)
        ok_sp, _, msg_sp = split_task_to_tickets(root, router, ui, raw_spec, tickets_dir=args.tickets_dir)
        if not ok_sp:
            ui.show_error(msg_sp)
        sys.exit(0 if ok_sp else 1)

    if task_text.lower() == "setup":
        ok_s, _ = run_cli_setup_wizard(root, ui, force=True)
        sys.exit(0 if ok_s else 1)

    if task_text.lower() == "update":
        ok_u, msg_u = perform_self_update()
        (ui.show_info if ok_u else ui.show_error)(msg_u)
        sys.exit(0 if ok_u else 1)

    if task_text.lower() == "uninstall":
        ok_un, msg_un = perform_uninstall(
            purge_config=bool(args.purge),
            yes=bool(args.yes),
            confirm_fn=ui.confirm_command,
        )
        (ui.show_info if ok_un else ui.show_error)(msg_un)
        sys.exit(0 if ok_un else 1)

    if task_text.lower() == "web":
        from vazir.web import run_web_server

        cfg = load_config(root, explicit_path=explicit)
        if args.prompt_mode in PROMPT_MODES:
            cfg.prompts.active_prompt = args.prompt_mode
        if _should_discover_ollama(cfg, args.model):
            ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
            merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4))
        router = _init_router(cfg, ui, model=args.model, selection_mode=args.mode, allow_fallback=allow_fallback)
        lsp = LSPManager(root)
        loop = _create_loop(
            root,
            cfg,
            router,
            lsp,
            ui,
            auto_confirm=args.yes,
            confirm_edits=confirm_edits,
            plan_mode=args.plan,
            access_level=access_level,
            close_lsp_on_finish=False,
        )
        state = AgentState(
            messages=[LLMMessage(role="system", content=loop._build_system_prompt())],
            prompt_mode=cfg.prompts.active_prompt,
        )
        sys.exit(
            run_web_server(
                root,
                cfg,
                router,
                lsp,
                loop,
                state,
                host=args.host,
                port=args.port,
                open_browser=not args.no_browser,
            )
        )

    if args.task and args.task[0].lower() == "skills":
        sub = args.task[1].lower() if len(args.task) > 1 else "list"
        target_dir = (root / ".vazir" / "skills") if args.project else None
        if sub in ("add", "install"):
            src = " ".join(args.task[2:]).strip()
            ok_sk, msg_sk = install_skill(
                src,
                skill_names=list(args.skill or []),
                target_base=target_dir,
                list_only=bool(args.list_only),
            )
            (ui.show_info if ok_sk else ui.show_error)(msg_sk)
            sys.exit(0 if ok_sk else 1)
        if sub in ("remove", "rm", "uninstall"):
            name_sk = " ".join(args.task[2:]).strip()
            ok_sk, msg_sk = remove_skill(name_sk, target_base=target_dir)
            (ui.show_info if ok_sk else ui.show_error)(msg_sk)
            sys.exit(0 if ok_sk else 1)
        reg = load_extensions_registry(root)
        if not reg.skills:
            ui.show_info("Навыки не найдены.")
        else:
            for sk_name, sk in sorted(reg.skills.items()):
                ui.show_info(f"  {sk_name} [{sk.source}] — {sk.description}")
        sys.exit(0)

    if args.task and args.task[0].lower() == "backlog":
        from vazir.backlog import run_backlog

        target_ticket = " ".join(args.task[1:]).strip() or None
        cfg = load_config(root, explicit_path=explicit)
        if args.prompt_mode in PROMPT_MODES:
            cfg.prompts.active_prompt = args.prompt_mode
        if _should_discover_ollama(cfg, args.model):
            ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
            merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4))
        router = _init_router(cfg, ui, model=args.model, selection_mode=args.mode, allow_fallback=allow_fallback)
        lsp = LSPManager(root)
        loop = _create_loop(
            root,
            cfg,
            router,
            lsp,
            ui,
            auto_confirm=args.yes,
            confirm_edits=confirm_edits,
            plan_mode=args.plan,
            access_level=access_level,
            close_lsp_on_finish=False,
        )
        sys.exit(run_backlog(
            root, cfg, router, lsp, loop, ui,
            tickets_dir=args.tickets_dir,
            use_worktree=bool(args.worktree),
            parallel=int(args.parallel or 1),
            from_github=bool(args.from_github),
            gh_label=str(args.label or ""),
            create_pr=bool(args.pr),
            adversarial=bool(args.adversarial),
            target_ticket=target_ticket,
        ))


    if task_text.lower() == "bench":
        from vazir.bench import BenchmarkRunner
        from vazir.bench.report import format_cli_report, print_comparison, run_with_progress

        cfg = load_config(root, explicit_path=explicit)
        if _should_discover_ollama(cfg, args.model):
            ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
            merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4))
        router = _init_router(cfg, ui, model=args.model, selection_mode=args.mode, allow_fallback=False)
        runner = BenchmarkRunner(cfg, router, root, dry_run=args.dry_run)
        suite = "project" if args.project else "prompt-check" if args.prompt_check else args.suite or cfg.bench.suite
        names = [n.strip() for n in args.compare.split(",") if n.strip()] or [args.model]
        try:
            reports = [run_with_progress(runner, suite, name, plain=args.plain) for name in names]
        except ValueError as e:
            ui.show_error(str(e))
            sys.exit(1)
        except KeyboardInterrupt:
            runner.cancel()
            sys.exit(130)
        if not reports[0].total_tasks:
            ui.show_error(f"Набор '{suite}' пуст или не найден.")
            sys.exit(1)
        print_comparison(reports, plain=args.plain) if len(reports) > 1 else print(format_cli_report(reports[0]))
        sys.exit(0)

    piped_stdin = ""
    if not sys.stdin.isatty():
        try:
            piped_stdin = sys.stdin.read().strip()
        except (OSError, ValueError):
            piped_stdin = ""
    if piped_stdin:
        task_text = f"{task_text}\n\n[STDIN]\n{piped_stdin}" if task_text else f"[STDIN]\n{piped_stdin}"

    if task_text or args.json_output:
        code = run_single_task(
            root,
            ui,
            task_text or "Помоги с текущим проектом.",
            config_path=explicit,
            auto_confirm=args.yes,
            confirm_edits=confirm_edits,
            plan_mode=args.plan,
            model=args.model,
            selection_mode=args.mode,
            prompt_mode=args.prompt_mode,
            allow_fallback=allow_fallback,
            access_level=access_level,
            json_output=args.json_output,
            adversarial=True if args.adversarial else None,
        )
        sys.exit(code)

    run_interactive_tui(
        root,
        ui,
        config_path=explicit,
        auto_confirm=args.yes,
        confirm_edits=confirm_edits,
        plan_mode=args.plan,
        model=args.model,
        selection_mode=args.mode,
        prompt_mode=args.prompt_mode,
        allow_fallback=allow_fallback,
        access_level=access_level,
        continue_last=args.continue_last,
        resume_id=args.resume,
        adversarial=True if args.adversarial else None,
    )


if __name__ == "__main__":
    main()
