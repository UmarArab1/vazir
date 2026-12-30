"""Точка входа vazir: интерактивный REPL/TUI на rich и автономный одноразовый запуск."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional, Sequence

from vazir import __version__
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
from vazir.context.mapper import (
    build_changed_summary,
    collect_files,
    render_code_map,
    render_full_map,
)
from vazir.context.notes import add_note, load_notes
from vazir.core.config import (
    MODEL_SELECTION_MODES,
    PROMPT_MODES,
    VazirConfig,
    ensure_user_configs,
    load_config,
    save_models_config,
    save_prompts_config,
)
from vazir.core.safety import SafetyManager
from vazir.core.sessions import SessionManager
from vazir.tools.fs import grep, read_file
from vazir.tools.lsp import LSPManager
from vazir.tools.runner import ExecutionRunner
from vazir.tui import HAS_TEXTUAL, VazirTextualApp, session_to_state, state_to_session
from vazir.ui import VazirUI

INTERACTIVE_HELP = """Команды vazir:
  /help                  — показать эту справку
  /map                   — карта кодовых файлов
  /tree [depth]          — дерево всех файлов проекта
  /changed               — список изменённых файлов в git
  /read <path> [s] [e]   — прочитать файл с номерами строк
  /grep <pattern>        — поиск по коду (regex)
  /notes                 — показать .ai/NOTES.md
  /note <text>           — добавить заметку в .ai/NOTES.md
  /checkpoints           — список чекпоинтов для /rewind
  /undo                  — откатить все изменения последней задачи агента
  /rewind [id]           — откат последнего или указанного чекпоинта
  /exec <cmd>            — выполнить команду через ExecutionRunner
  /models                — статус каскада моделей
  /model [name|auto]     — выбрать активную модель или вернуть каскад
  /mode [auto|primary|fast|manual] — режим автовыбора моделей
  /prompt [default|custom|<text>]  — базовый CLI или CLI + пользовательский поверх
  /config                — пути к раздельным конфигам (models.json, cli.json, prompts.json)
  /sessions              — список сохранённых сессий проекта
  /new [title]           — создать новую сессию
  /load <id>             — загрузить сессию по ID
  /cost                  — статистика шагов, токенов и стоимости сессии
  /clear                 — очистить историю диалога (чекпоинты /undo сохраняются)
  /lsp                   — обнаруженные LSP-серверы
  /exit                  — выход

Обычный ввод без `/` отправляется в автономный ReAct-агент (AgentLoop)."""


def _handle_slash_command(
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
) -> bool:
    """Обрабатывает slash-команду; возвращает False при запросе выхода."""
    cmd, _, arg = line.partition(' ')
    arg = arg.strip()

    if cmd in ("/exit", "/quit"):
        return False
    if cmd == "/help":
        ui.show_info(INTERACTIVE_HELP)
    elif cmd == "/map":
        entries, _ = collect_files(
            root,
            all_files=False,
            ignore_dirs=cfg.project.ignore_dirs,
            ignore_files=cfg.project.ignore_files,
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
    elif cmd == "/read":
        parts = arg.split()
        if not parts or (len(parts) > 1 and not parts[1].isdigit()) or (len(parts) > 2 and not parts[2].isdigit()):
            ui.show_warning("Использование: /read <path> [start_line] [end_line]")
            return True
        start = int(parts[1]) if len(parts) > 1 else 1
        end = int(parts[2]) if len(parts) > 2 else None
        ok, out = read_file(root, parts[0], start, end)
        if ok:
            lang = Path(parts[0]).suffix.lstrip('.') or 'text'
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
        for cp in cps:
            label = f" — {cp['label']}" if cp["label"] else ""
            ui.show_info(f"  {cp['id']} ({len(cp['files'])} files){label}")
    elif cmd == "/undo":
        if state is None:
            ui.show_warning("Нет задач агента для отката.")
        else:
            ok, msg = loop.undo_last_task(state)
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/rewind":
        ok, msg = SafetyManager.rewind_to(root, arg) if arg else SafetyManager.rollback(root)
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
            auto_confirm=auto_confirm,
            confirm_fn=ui.confirm_command,
        )
        (ui.show_info if ok else ui.show_error)(out)
    elif cmd == "/models":
        ui.show_info("Каскад моделей:")
        for s in router.status_lines():
            ui.show_info(s)
    elif cmd == "/model":
        if not arg:
            ui.show_info("Каскад моделей:")
            for s in router.status_lines():
                ui.show_info(s)
        else:
            ok, msg = router.select_model(arg)
            if ok:
                cfg.selection_mode = router.selection_mode
                cfg.active_model = router.active_model
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/mode":
        if not arg:
            ui.show_info(f"Текущий режим моделей: {router.selection_mode} (доступны: {', '.join(MODEL_SELECTION_MODES)})")
        else:
            ok, msg = router.set_selection_mode(arg)
            if ok:
                cfg.selection_mode = router.selection_mode
                cfg.active_model = router.active_model
            (ui.show_info if ok else ui.show_warning)(msg)
    elif cmd == "/prompt":
        if not arg or arg == "show":
            mode = (state.prompt_mode if state and state.prompt_mode else cfg.prompts.active_prompt)
            ui.show_info(f"Активный системный промпт: {mode}")
            ui.show_info(loop._build_system_prompt(state))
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
        ui.show_info("Конфигурационные файлы:")
        for key, path in sorted(cfg.config_files.items()):
            ui.show_info(f"  {key}: {path}")
        if cfg.source_path:
            ui.show_info(f"  project: {cfg.source_path}")
        if not cfg.config_files and not cfg.source_path:
            ui.show_info("  (используются встроенные настройки)")
    elif cmd == "/sessions":
        mgr = SessionManager(root)
        items = mgr.list_sessions()
        if not items:
            ui.show_info("Сохранённых сессий нет.")
        for rec in items:
            ui.show_info(f"  {rec.id} — {rec.title} ({len(rec.messages)} msgs)")
    elif cmd == "/new":
        if state is not None:
            state.messages = [LLMMessage(role="system", content=loop._build_system_prompt(state))]
            state.steps.clear()
            state.modified_files.clear()
            state.read_cache.clear()
            state.file_read_versions.clear()
        rec = SessionManager(root).create_session(
            title=arg or "Новая сессия",
            selection_mode=router.selection_mode,
            active_model=router.active_model,
            prompt_mode=cfg.prompts.active_prompt,
        )
        ui.show_info(f"Создана новая сессия: {rec.id}")
    elif cmd == "/load":
        if not arg:
            ui.show_warning("Использование: /load <session_id>")
            return True
        rec = SessionManager(root).load(arg)
        if rec is None:
            ui.show_warning(f"Сессия '{arg}' не найдена.")
            return True
        if state is not None:
            loaded = session_to_state(rec, loop._build_system_prompt())
            state.messages = loaded.messages
            state.modified_files = loaded.modified_files
            state.undo_stack = loaded.undo_stack
            state.undo_files = loaded.undo_files
            state.prompt_mode = loaded.prompt_mode
            state.total_cost_usd = loaded.total_cost_usd
            state.total_input_tokens = loaded.total_input_tokens
            state.total_output_tokens = loaded.total_output_tokens
        ui.show_info(f"Загружена сессия {rec.id}: {rec.title}")
    elif cmd == "/cost":
        if state is None or not state.steps:
            ui.show_info("Статистика сессии пока пуста (0 шагов, $0.0000).")
        else:
            ui.show_info(
                f"Сессия: {len(state.steps)} шагов | "
                f"input={state.total_input_tokens} tok | output={state.total_output_tokens} tok | "
                f"стоимость=${state.total_cost_usd:.4f}"
            )
    elif cmd == "/clear":
        if state is not None:
            state.messages = [LLMMessage(role="system", content=loop._build_system_prompt())]
            state.steps.clear()
            state.modified_files.clear()
            state.total_cost_usd = 0.0
            state.total_input_tokens = 0
            state.total_output_tokens = 0
            state.last_steps = 0
            state.last_input_tokens = 0
            state.last_output_tokens = 0
            state.last_cost_usd = 0.0
            state.last_model = ""
        ui.show_info("История диалога очищена (стек чекпоинтов /undo сохранён).")
    elif cmd == "/lsp":
        servers = lsp.available_servers()
        if not servers:
            ui.show_info("LSP-серверы не найдены (pyright-langserver, typescript-language-server, rust-analyzer, gopls).")
        else:
            for lang, server_cmd in servers.items():
                ui.show_info(f"  {lang}: {' '.join(server_cmd)}")
    else:
        ui.show_warning(f"Неизвестная команда: {cmd}. Введите /help для списка команд.")
    return True


def _create_loop(
    root: Path,
    cfg: VazirConfig,
    router: ModelRouter,
    lsp: LSPManager,
    ui: VazirUI,
    *,
    auto_confirm: bool,
) -> AgentLoop:
    def _on_event(kind: str, msg: str) -> None:
        if kind == "stream_end":
            ui.end_stream()
            return
        ui.show_event(kind, msg)

    return AgentLoop(
        root,
        cfg,
        router,
        lsp=lsp,
        on_event=_on_event,
        on_token=ui.stream_token,
        confirm_fn=ui.confirm_command,
        auto_confirm=auto_confirm,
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
    model: Optional[str] = None,
    selection_mode: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> int:
    """Выполняет одну задачу автономно из CLI и завершается с кодом возврата."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
    router = _init_router(cfg, ui, model=model, selection_mode=selection_mode, allow_fallback=allow_fallback)
    lsp = LSPManager(root)
    loop = _create_loop(root, cfg, router, lsp, ui, auto_confirm=auto_confirm)
    try:
        answer, st = loop.run(task)
        ui.show_answer(answer, already_streamed=True)
        ui.show_stats(st.last_steps, st.last_input_tokens, st.last_output_tokens, st.last_cost_usd, st.last_model)
        return 0
    except RouterError as e:
        ui.end_stream()
        ui.show_error(str(e))
        return 1
    except KeyboardInterrupt:
        ui.end_stream()
        ui.show_warning("Задача прервана (Ctrl+C).")
        return 130


def run_interactive_tui(
    root: Path,
    ui: VazirUI,
    *,
    config_path: Optional[Path] = None,
    auto_confirm: bool = False,
    model: Optional[str] = None,
    selection_mode: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> None:
    """Интерактивная сессия vazir поверх автономного агентного цикла (классический REPL)."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
    router = _init_router(cfg, ui, model=model, selection_mode=selection_mode, allow_fallback=allow_fallback)
    lsp = LSPManager(root)
    loop = _create_loop(root, cfg, router, lsp, ui, auto_confirm=auto_confirm)

    cfg_label = str(cfg.source_path or cfg.user_config_path or cfg.config_files.get("cli", "")) or None
    ui.show_banner(__version__, root.name, cfg_label)

    state = AgentState(
        messages=[LLMMessage(role="system", content=loop._build_system_prompt())],
        prompt_mode=cfg.prompts.active_prompt,
    )
    while True:
        try:
            line = ui.prompt_input("vazir> ")
        except (EOFError, KeyboardInterrupt):
            ui.show_info("\nВыход.")
            return
        if not line:
            continue

        if line.startswith('/'):
            if not _handle_slash_command(
                line, root, cfg, router, lsp, loop, state, ui, auto_confirm=auto_confirm
            ):
                return
            continue

        try:
            answer, state = loop.run(line, state=state)
            ui.show_answer(answer, already_streamed=True)
            ui.show_stats(
                state.last_steps,
                state.last_input_tokens,
                state.last_output_tokens,
                state.last_cost_usd,
                state.last_model,
            )
        except KeyboardInterrupt:
            ui.end_stream()
            ui.show_warning("Задача прервана (Ctrl+C). Сессия и чекпоинты /undo сохранены.")
        except RouterError as e:
            ui.end_stream()
            ui.show_error(str(e))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vazir",
        description="vazir — автономный локальный coding-агент с чекпоинтами, LSP и TUI",
    )
    p.add_argument("task", nargs="*", help="Необязательная задача для автономного одноразового запуска")
    p.add_argument("--version", action="version", version=f"vazir {__version__}")
    p.add_argument("--config", type=str, help="Путь к файлу конфигурации (.json/.toml)")
    p.add_argument("--model", type=str, help="Имя, модель или провайдер из конфигурации")
    p.add_argument("--mode", choices=MODEL_SELECTION_MODES, help="Режим автовыбора моделей (auto/primary/fast/manual)")
    p.add_argument("--prompt-mode", choices=PROMPT_MODES, help="Системный промпт (default или custom)")
    p.add_argument("--no-fallback", action="store_true", help="Не переключаться на резервные модели каскада")
    p.add_argument("--yes", "-y", action="store_true", help="Автоматически подтверждать команды вне белого списка")
    p.add_argument("--plain", action="store_true", help="Отключить rich-оформление (чистый текст)")
    p.add_argument("--classic", action="store_true", help="Использовать строчный REPL вместо полноэкранного TUI")
    return p


def main(argv: Optional[Sequence[str]] = None) -> None:
    # Консоль Windows по умолчанию в cp1251/cp866: без этого эмодзи роняют скрипт.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass

    try:
        ensure_user_configs()
    except OSError:
        pass

    args = build_parser().parse_args(argv)
    root = Path.cwd().resolve()
    explicit = Path(args.config) if args.config else None
    ui = VazirUI(force_plain=args.plain)

    task_text = " ".join(args.task).strip()
    allow_fallback: Optional[bool] = False if args.no_fallback else None
    if task_text:
        code = run_single_task(
            root,
            ui,
            task_text,
            config_path=explicit,
            auto_confirm=args.yes,
            model=args.model,
            selection_mode=args.mode,
            prompt_mode=args.prompt_mode,
            allow_fallback=allow_fallback,
        )
        sys.exit(code)

    cfg = load_config(root, explicit_path=explicit)
    if args.prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = args.prompt_mode
    if HAS_TEXTUAL and not args.plain and not args.classic and cfg.ui.mode == "tui":
        router = _init_router(
            cfg,
            ui,
            model=args.model,
            selection_mode=args.mode,
            allow_fallback=allow_fallback,
        )
        lsp = LSPManager(root)
        app = VazirTextualApp(
            root,
            cfg,
            router,
            lsp,
            auto_confirm=args.yes,
            slash_handler=_handle_slash_command,
        )
        app.run(mouse=cfg.ui.mouse_enabled)
        return

    run_interactive_tui(
        root,
        ui,
        config_path=explicit,
        auto_confirm=args.yes,
        model=args.model,
        selection_mode=args.mode,
        prompt_mode=args.prompt_mode,
        allow_fallback=allow_fallback,
    )


if __name__ == "__main__":
    main()
