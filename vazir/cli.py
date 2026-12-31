"""Точка входа vazir: интерактивный REPL/TUI на rich и автономный одноразовый запуск."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from vazir import __version__
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
from vazir.context.mapper import (
    build_changed_summary,
    collect_files,
    render_code_map,
    render_full_map,
)
from vazir.context.extensions import install_extension, remove_extension
from vazir.context.notes import add_note, load_notes
from vazir.core.config import (
    MODEL_SELECTION_MODES,
    PROMPT_MODES,
    THINKING_LEVELS,
    VazirConfig,
    discover_ollama_models,
    ensure_user_configs,
    load_config,
    merge_ollama_models,
)
from vazir.core.doctor import format_doctor_report, run_doctor
from vazir.core.safety import SafetyManager
from vazir.core.sessions import SessionManager, SessionRecord
from vazir.tools.fs import grep, read_file
from vazir.tools.lsp import LSPManager
from vazir.tools.mcp import import_external_mcp_configs
from vazir.tools.runner import ExecutionRunner
from vazir.tui import (
    HAS_TEXTUAL,
    VazirTextualApp,
    extract_user_prompt_text,
    session_to_state,
    state_to_session,
)
from vazir.ui import VazirUI

try:
    from rich import box
    from rich.console import Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    _HAS_RICH = True
except ImportError:
    _HAS_RICH = False

_HELP_SECTIONS: List[Tuple[str, List[Tuple[str, str]]]] = [
    (
        "Код и контекст",
        [
            ("/map", "карта кодовых файлов"),
            ("/tree [depth]", "дерево всех файлов проекта"),
            ("/changed", "список изменённых файлов в git"),
            ("/read <path> [s] [e]", "прочитать файл с номерами строк"),
            ("/grep <pattern>", "поиск по коду (regex)"),
            ("/notes", "показать .ai/NOTES.md"),
            ("/note <text>", "добавить заметку в .ai/NOTES.md"),
            ("/lsp", "обнаруженные LSP-серверы"),
        ],
    ),
    (
        "Агент и откат",
        [
            ("/plan [on|off]", "режим планирования (read-only без правок)"),
            ("/compact", "сжать историю диалога через fast-модель"),
            ("/undo", "откатить изменения последней задачи агента"),
            ("/checkpoints", "список чекпоинтов для /rewind"),
            ("/rewind [id]", "откат последнего или указанного чекпоинта"),
            ("/exec <cmd>", "выполнить команду через ExecutionRunner"),
        ],
    ),
    (
        "Модели и промпт",
        [
            ("/models", "статус каскада моделей"),
            ("/model [name|auto]", "выбрать активную модель или вернуть каскад"),
            ("/mode [auto|primary|fast|manual]", "режим автовыбора моделей"),
            ("/think [auto|off|low|medium|high]", "глубина рассуждений модели"),
            ("/prompt [default|custom|<text>]", "базовый CLI или CLI + пользовательский поверх"),
        ],
    ),
    (
        "Сессии и система",
        [
            ("/sessions", "список сохранённых сессий проекта"),
            ("/new [title]", "создать новую сессию"),
            ("/load [id|№]", "загрузить сессию по ID или номеру (алиас: /session)"),
            ("/history [all|N]", "показать историю сообщений текущей сессии"),
            ("/skills", "обнаруженные навыки (SKILL.md)"),
            ("/mcp [import|reload]", "статус, импорт и перезагрузка MCP-серверов"),
            ("/extensions [add|remove|reload]", "расширения и пользовательские команды"),
            ("/confirm-edits [on|off]", "подтверждение каждой правки перед записью"),
            ("/doctor", "диагностика конфигов, ключей, Ollama и LSP"),
            ("/cost", "статистика шагов, токенов и стоимости сессии"),
            ("/clear", "очистить историю диалога (/undo сохраняются)"),
            ("/config", "пути к раздельным конфигам"),
            ("/help", "показать эту справку"),
            ("/exit", "выход"),
        ],
    ),
]


def _build_plain_help() -> str:
    lines = ["Команды vazir:"]
    for section, rows in _HELP_SECTIONS:
        lines.append(f"\n[{section}]")
        for cmd, desc in rows:
            lines.append(f"  {cmd:<32} — {desc}")
    lines.append("\nВвод: @путь прикрепляет файл, Tab дополняет команды/@пути, ↑↓ история, Ctrl+C прерывает задачу.")
    lines.append("Обычный ввод без `/` отправляется в автономный ReAct-агент (AgentLoop).")
    return "\n".join(lines)


INTERACTIVE_HELP = _build_plain_help()


def _render_table(
    ui: VazirUI,
    title: str,
    columns: List[Tuple[str, str]],
    rows: List[List[str]],
    *,
    border_style: str = "cyan",
) -> None:
    if _HAS_RICH and ui.console is not None:
        table = Table(box=box.SIMPLE, show_header=bool(columns), header_style="bold cyan", pad_edge=False)
        for col_name, col_style in columns:
            table.add_column(col_name, style=col_style)
        for row in rows:
            # Text() отключает парсинг [скобок] как Rich-тегов (например, [key found], [missing $KEY]).
            table.add_row(*(Text(cell, no_wrap=False) for cell in row))
        ui.console.print(
            Panel(
                table,
                title=Text(title),
                title_align="left",
                border_style=border_style,
                box=box.ROUNDED,
                padding=(0, 1),
            )
        )
    else:
        ui.show_info(f"{title}:")
        for row in rows:
            ui.show_info("  " + " — ".join(cell for cell in row if cell))


def _show_help(ui: VazirUI) -> None:
    if _HAS_RICH and ui.console is not None:
        blocks = []
        for section, rows in _HELP_SECTIONS:
            table = Table.grid(padding=(0, 2))
            table.add_column(style="bold cyan", min_width=32)
            table.add_column(style="white")
            for cmd, desc in rows:
                table.add_row(Text(cmd, style="bold cyan"), Text(desc))
            blocks.append(Text(section, style="bold yellow"))
            blocks.append(table)
            blocks.append(Text(""))
        blocks.append(Text("Ввод: @путь — прикрепить файл · Tab — дополнение · ↑↓ — история · Ctrl+C — прервать", style="dim"))
        blocks.append(Text("Обычный ввод без `/` отправляется в автономный ReAct-агент (AgentLoop).", style="dim"))
        ui.console.print(
            Panel(
                Group(*blocks),
                title="Справка vazir",
                title_align="left",
                border_style="cyan",
                box=box.ROUNDED,
                padding=(1, 2),
            )
        )
    else:
        ui.show_info(INTERACTIVE_HELP)


def _show_session_history(ui: VazirUI, state: Optional[AgentState], *, limit: Optional[int] = None) -> None:
    if state is None:
        ui.show_info("История сессии пуста.")
        return
    turns: List[Tuple[str, str]] = []
    for m in state.messages:
        if m.role == "user":
            txt = extract_user_prompt_text(m.content)
            if not txt or txt.startswith("Verification failed."):
                continue
            turns.append(("user", txt))
        elif m.role == "assistant":
            if m.content.strip():
                turns.append(("assistant", m.content.strip()))
            elif m.tool_calls:
                calls = ", ".join(tc.name for tc in m.tool_calls)
                turns.append(("tools", f"[вызов инструментов: {calls}]"))
    if not turns:
        ui.show_info("История сообщений сессии пуста.")
        return
    total = len(turns)
    shown = turns[-limit:] if (limit is not None and total > limit) else turns
    if limit is not None and total > limit:
        ui.show_info(f"... показаны последние {len(shown)} из {total} сообщений (/history all — показать все)")
    for kind, text in shown:
        if kind == "user":
            if _HAS_RICH and ui.console is not None:
                ui.console.print()
                ui.console.print(Text(f"▸ Вы: {text}", style="bold cyan"))
            else:
                ui.show_info(f"\n▸ Вы: {text}")
        elif kind == "tools":
            ui.show_info(f"  {text}")
        else:
            ui.show_answer(text, already_streamed=False)


def _show_models_status(ui: VazirUI, router: ModelRouter) -> List[dict]:
    ready_rows, missing_notes = router.model_table_data()
    active = router.active_model or "auto"
    fallback_tag = "on" if router.allow_fallback else "off"
    title = f"Модели · режим: {router.selection_mode} · активная: {active} · fallback: {fallback_tag}"
    if _HAS_RICH and ui.console is not None:
        table_rows = [
            [r["idx"], r["name"], r["provider"], r["model"], r["tier"], r["status"]]
            for r in ready_rows
        ]
        if table_rows:
            _render_table(
                ui,
                title,
                [
                    ("#", "dim"),
                    ("Имя", "bold cyan"),
                    ("Провайдер", ""),
                    ("Модель", "dim"),
                    ("Tier", ""),
                    ("Статус", "green"),
                ],
                table_rows,
            )
        else:
            ui.show_warning("Нет доступных моделей (проверьте API-ключи или запустите Ollama).")
        if missing_notes:
            ui.show_info("Нет API-ключей: " + ", ".join(missing_notes))
    else:
        ui.show_info(title + ":")
        for r in ready_rows:
            ui.show_info(f"  {r['idx']}. {r['name']} ({r['provider']}: {r['model']}) [{r['tier']}, {r['status']}]")
        if missing_notes:
            ui.show_info("  Нет API-ключей: " + ", ".join(missing_notes))
    return ready_rows


def _sync_ui_custom_commands(ui: VazirUI, loop: AgentLoop) -> None:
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
    session_ref: Optional[dict[str, Optional[SessionRecord]]] = None,
) -> bool:
    """Обрабатывает slash-команду; возвращает False при запросе выхода."""
    cmd, _, arg = line.partition(" ")
    arg = arg.strip()

    if cmd in ("/exit", "/quit"):
        return False
    if cmd == "/help":
        _show_help(ui)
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
        else:
            rows = [[str(cp["id"]), f"{len(cp['files'])} files", cp["label"] or "—"] for cp in cps]
            _render_table(ui, "Чекпоинты", [("ID", "bold cyan"), ("Файлы", "dim"), ("Метка", "")], rows)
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
    elif cmd == "/doctor":
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        tags = discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.8)
        if tags and merge_ollama_models(cfg, tags, base_url=ollama_cfg.base_url if ollama_cfg else None):
            router.models = list(cfg.models)
        checks = run_doctor(root, cfg, router, lsp)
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
    elif cmd == "/models":
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        tags = discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.5)
        if tags and merge_ollama_models(cfg, tags, base_url=ollama_cfg.base_url if ollama_cfg else None):
            router.models = list(cfg.models)
        _show_models_status(ui, router)
    elif cmd == "/model":
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        tags = discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.4)
        if tags and merge_ollama_models(cfg, tags, base_url=ollama_cfg.base_url if ollama_cfg else None):
            router.models = list(cfg.models)
        ready_rows, _ = router.model_table_data()
        if not arg:
            ready_rows = _show_models_status(ui, router)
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
            (ui.show_info if ok else ui.show_warning)(msg)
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
            _render_table(ui, "Конфигурационные файлы", [("Раздел", "bold cyan"), ("Путь", "")], rows)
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
            _render_table(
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
            state.total_steps = 0
            state.last_steps = 0
            state.last_input_tokens = 0
            state.last_output_tokens = 0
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
            _render_table(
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
        if target_id.isdigit() and items:
            idx_num = int(target_id)
            if 1 <= idx_num <= len(items):
                target_id = items[idx_num - 1].id
        rec = mgr.load(target_id)
        if rec is None:
            matches = [item for item in items if item.id.startswith(target_id) or item.id.endswith(target_id)]
            if len(matches) == 1:
                rec = matches[0]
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
        _show_session_history(ui, state, limit=8)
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
            rows = [[
                str(steps_count),
                str(state.total_input_tokens),
                str(state.total_output_tokens),
                f"${state.total_cost_usd:.4f}",
            ]]
            _render_table(
                ui,
                "Статистика сессии",
                [("Шаги", "bold cyan"), ("Input tok", ""), ("Output tok", ""), ("Стоимость", "green")],
                rows,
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
            state.total_steps = 0
            state.last_steps = 0
            state.last_input_tokens = 0
            state.last_output_tokens = 0
            state.last_cost_usd = 0.0
            state.last_model = ""
        ui.show_info("История диалога очищена (стек чекпоинтов /undo сохранён).")
    elif cmd == "/skills":
        skills = loop.extensions.skills
        if not skills:
            ui.show_info(
                "Навыки (SKILL.md) не найдены. Поддерживаются: "
                ".vazir/skills, .agents/skills, .claude/skills, .gemini/skills, .codex/skills."
            )
        else:
            rows = [[s.name, s.source, s.description[:72]] for _, s in sorted(skills.items())]
            _render_table(ui, "Навыки (Agent Skills)", [("Имя", "bold cyan"), ("Источник", "dim"), ("Описание", "")], rows)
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
                _render_table(ui, "MCP-серверы", [("Имя", "bold cyan"), ("Тип", ""), ("Источник", "dim"), ("Эндпоинт", "dim"), ("Статус", "green")], rows)
            else:
                ui.show_info("MCP-серверы не настроены.")
        else:
            rows = loop.mcp.status_rows()
            if not rows:
                ui.show_info("MCP-серверы не настроены (.mcp.json, .vazir/mcp.json или /mcp import).")
            else:
                _render_table(ui, "MCP-серверы", [("Имя", "bold cyan"), ("Тип", ""), ("Источник", "dim"), ("Эндпоинт", "dim"), ("Статус", "green")], rows)
    elif cmd == "/extensions":
        sub, _, rest = arg.partition(" ")
        sub_low = sub.strip().lower()
        rest = rest.strip()
        if sub_low in ("add", "install"):
            ok, msg = install_extension(rest)
            if ok:
                loop.reload_extensions()
                _sync_ui_custom_commands(ui, loop)
                if state is not None:
                    loop.refresh_system_prompt(state)
            (ui.show_info if ok else ui.show_warning)(msg)
        elif sub_low in ("remove", "rm", "uninstall"):
            ok, msg = remove_extension(rest)
            if ok:
                loop.reload_extensions()
                _sync_ui_custom_commands(ui, loop)
                if state is not None:
                    loop.refresh_system_prompt(state)
            (ui.show_info if ok else ui.show_warning)(msg)
        elif sub_low == "reload":
            loop.reload_extensions()
            _sync_ui_custom_commands(ui, loop)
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
                _render_table(ui, "Расширения", [("Имя", "bold cyan"), ("Версия", "dim"), ("Источник", "dim"), ("Вкл", ""), ("Описание", "")], rows)
            else:
                ui.show_info("Расширения не установлены (/extensions add <path|git-url>).")
            if cmds:
                c_rows = [[f"/{n}", c.source, c.description[:60]] for n, c in sorted(cmds.items())]
                _render_table(ui, "Пользовательские команды", [("Команда", "bold cyan"), ("Источник", "dim"), ("Описание", "")], c_rows)
    elif cmd == "/lsp":
        servers = lsp.available_servers()
        if not servers:
            ui.show_info("LSP-серверы не найдены (pyright-langserver, typescript-language-server, rust-analyzer, gopls).")
        else:
            rows = [[lang, " ".join(server_cmd)] for lang, server_cmd in servers.items()]
            _render_table(ui, "LSP-серверы", [("Язык", "bold cyan"), ("Команда", "")], rows)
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
) -> int:
    """Выполняет одну задачу автономно из CLI и завершается с кодом возврата."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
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
    )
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
    confirm_edits: Optional[bool] = None,
    plan_mode: bool = False,
    model: Optional[str] = None,
    selection_mode: Optional[str] = None,
    prompt_mode: Optional[str] = None,
    allow_fallback: Optional[bool] = None,
) -> None:
    """Интерактивная сессия vazir поверх автономного агентного цикла (классический REPL)."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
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
        close_lsp_on_finish=False,
    )

    _sync_ui_custom_commands(ui, loop)
    cfg_label = str(cfg.source_path or cfg.user_config_path or cfg.config_files.get("cli", "")) or None
    sess_mgr = SessionManager(root)
    sessions_list = sess_mgr.list_sessions()
    session_ref: dict[str, Optional[SessionRecord]] = {"record": None}
    active_session_title = "новая сессия"

    avail = router.available_models()
    active_model = router.active_model or (avail[0].name if avail else "нет модели")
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

    state = AgentState(
        messages=[LLMMessage(role="system", content=loop._build_system_prompt())],
        prompt_mode=cfg.prompts.active_prompt,
    )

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
            avail = router.available_models()
            active_model = router.active_model or (avail[0].name if avail else "нет модели")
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
                root=root,
            )
            try:
                line = ui.prompt_input("vazir> ")
            except (EOFError, KeyboardInterrupt):
                ui.show_info("\nВыход.")
                return
            if not line:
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
                        ):
                            return
                    except KeyboardInterrupt:
                        ui.show_warning("Команда прервана (Ctrl+C).")
                    continue

            try:
                answer, state = loop.run(line, state=state)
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
                )
            except KeyboardInterrupt:
                ui.end_stream()
                if any(m.role == "user" for m in state.messages):
                    _persist_repl_session()
                ui.show_warning("Задача прервана (Ctrl+C). Сессия и чекпоинты /undo сохранены.")
            except RouterError as e:
                ui.end_stream()
                ui.show_error(str(e))
    finally:
        lsp.close_all()
        loop.mcp.close_all()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vazir",
        description="vazir — автономный локальный coding-агент с чекпоинтами, LSP и TUI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  vazir                         запуск классического REPL (по умолчанию)\n"
            "  vazir --tui                   запуск полноэкранного TUI с левой панелью сессий\n"
            "  vazir \"добавь тесты\"          одноразовый автономный запуск\n"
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
    p.add_argument("--plain", action="store_true", help="Отключить rich-оформление (чистый текст)")
    p.add_argument("--classic", action="store_true", help="Использовать минималистичный inline CLI (режим по умолчанию)")
    p.add_argument("--tui", action="store_true", help="Запустить полноэкранный TUI с левой панелью сессий")
    p.add_argument("--mouse", action="store_true", help="Включить захват мыши в --tui (отключает обычное выделение текста)")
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
    ui = VazirUI(force_plain=args.plain)

    task_text = " ".join(args.task).strip()
    allow_fallback: Optional[bool] = False if args.no_fallback else None
    confirm_edits: Optional[bool] = True if args.confirm_edits else None

    if task_text.lower() == "doctor":
        cfg = load_config(root, explicit_path=explicit)
        ollama_cfg = next((m for m in cfg.models if m.provider == "ollama"), None)
        merge_ollama_models(cfg, discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.8))
        router = _init_router(cfg, ui, model=args.model, selection_mode=args.mode, allow_fallback=allow_fallback)
        checks = run_doctor(root, cfg, router, LSPManager(root))
        ui.show_info(format_doctor_report(checks))
        sys.exit(1 if any(c.status == "ERR" for c in checks) else 0)

    if task_text:
        code = run_single_task(
            root,
            ui,
            task_text,
            config_path=explicit,
            auto_confirm=args.yes,
            confirm_edits=confirm_edits,
            plan_mode=args.plan,
            model=args.model,
            selection_mode=args.mode,
            prompt_mode=args.prompt_mode,
            allow_fallback=allow_fallback,
        )
        sys.exit(code)

    cfg = load_config(root, explicit_path=explicit)
    if args.prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = args.prompt_mode
    if args.tui and HAS_TEXTUAL and not args.plain and not args.classic:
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
            confirm_edits=confirm_edits,
            plan_mode=args.plan,
            slash_handler=_handle_slash_command,
        )
        app.run(mouse=bool(args.mouse))
        return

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
    )


if __name__ == "__main__":
    main()