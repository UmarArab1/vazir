"""Терминальный рендер CLI, таблиц, справки и табового меню настроек."""

from __future__ import annotations

import sys
from typing import Callable, List, Optional, Tuple

from vazir.agent.loop import AgentState
from vazir.agent.router import ModelRouter
from vazir.core.config import MODEL_SELECTION_MODES, PROMPT_MODES, THINKING_LEVELS, VazirConfig
from vazir.core.sessions import extract_user_prompt_text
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

try:
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import HSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style as PTStyle

    _HAS_PT_APP = True
except ImportError:
    _HAS_PT_APP = False

_HELP_SECTIONS: List[Tuple[str, List[Tuple[str, str]]]] = [
    (
        "Код и контекст",
        [
            ("/map", "карта кодовых файлов"),
            ("/tree [depth]", "дерево всех файлов проекта"),
            ("/changed", "список изменённых файлов в git"),
            ("/diff [path]", "цветной git diff рабочей копии"),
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
            ("/undo [path]", "откатить изменения последней задачи или одного файла"),
            ("/retry", "откатить последний ход и повторить запрос заново"),
("/resume-turn", "продолжить прерванный ход с места остановки"),
            ("/restore <path> [id]", "восстановить один файл из чекпоинта"),
            ("/checkpoints [id]", "список чекпоинтов или детали по ID"),
            ("/rewind [id] [path]", "откат последнего/указанного чекпоинта или файла"),
            ("/commit", "сгенерировать commit по staged diff и подтвердить"),
("/release-notes [tag]", "сгенерировать Markdown release notes по git log"),
            ("/exec <cmd> (!cmd)", "выполнить команду через ExecutionRunner"),
        ],
    ),
    (
        "Модели и промпт",
        [
            ("/models", "статус каскада моделей и cooldown"),
            ("/model [name|auto]", "выбрать активную модель или вернуть каскад"),
            ("/mode [auto|smart|primary|fast|manual]", "режим автовыбора моделей"),
            ("/fallback [on|off]", "переключение резервных моделей каскада"),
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
            ("/delete <id|№>", "удалить сохранённую сессию"),
            ("/export [md|json|html] [path]", "экспортировать сессию в .md, .json или интерактивный .html"),
            ("/history [all|N]", "показать историю сообщений текущей сессии"),
            ("/skills [add|remove]", "навыки SKILL.md и установка из GitHub"),
("/review [staged]", "независимое ревью diff субагентом-критиком"),
            ("/adversarial [file]", "запустить Red Team атаку (/duel) на diff или модуль"),
            ("/backlog [ticket]", "выполнить тикеты из .ai/tickets/ в отдельных ветках"),
            ("/mcp [import|reload]", "статус, импорт и перезагрузка MCP-серверов"),
            ("/extensions [add|remove|reload]", "расширения и пользовательские команды"),
            ("/confirm-edits [on|off]", "подтверждение каждой правки перед записью"),
            ("/access [workspace|inspect|full]", "уровень доступа к ПК"),
            ("/setup", "мастер первой настройки API-ключей, моделей и CLI"),
            ("/settings [key val]", "интерактивное табовое меню настроек"),
            ("/doctor [--ping]", "диагностика конфигов, ключей, Ollama, LSP и пинг моделей"),
            ("/copy", "скопировать последний ответ модели в буфер обмена"),
            ("/tasks [stop|logs] [id]", "активные фоновые задачи и управление ими"),
            ("/untaint", "сбросить флаг недоверенного веб-контента [TAINT]"),
            ("/split <задача|файл>", "разбить большую задачу на тикеты .ai/tickets/*.md"),
("/remote [list|add|<host> <cmd>]", "именованные SSH-профили (.vazir/hosts.json) и запуск команд"),
("/web [port]", "запустить Web UI с текущей сессией и синхронизацией при возврате"),
            ("/cost", "статистика шагов, токенов и стоимости по моделям"),
            ("/clear", "очистить историю диалога (/undo сохраняются)"),
            ("/config", "пути к раздельным конфигам"),
            ("/help", "показать эту справку"),
            ("/exit", "выход"),
        ],
    ),
]


def build_plain_help() -> str:
    lines = ["Команды vazir:"]
    for section, rows in _HELP_SECTIONS:
        lines.append(f"\n[{section}]")
        for cmd, desc in rows:
            lines.append(f"  {cmd:<32} — {desc}")
    lines.append("\nВвод: @путь прикрепляет файл, Tab дополняет команды/@пути, Shift+Tab меняет режим, ↑↓ история.")
    lines.append("Обычный ввод без `/` и `!` отправляется в автономный ReAct-агент (AgentLoop).")
    return "\n".join(lines)


INTERACTIVE_HELP = build_plain_help()


def render_table(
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


def show_help(ui: VazirUI) -> None:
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
        blocks.append(Text("Ввод: @путь — файл · Tab — дополнение · Shift+Tab — режим · ↑↓ — история · Ctrl+C — прервать", style="dim"))
        blocks.append(Text("Обычный ввод без `/` и `!` отправляется в автономный ReAct-агент (AgentLoop).", style="dim"))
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


def show_session_history(ui: VazirUI, state: Optional[AgentState], *, limit: Optional[int] = None) -> None:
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
            u_lines = text.splitlines()
            if len(u_lines) > 15:
                text = "\n".join(u_lines[:5]) + f"\n... (+{len(u_lines) - 5} строк)"
            if _HAS_RICH and ui.console is not None:
                ui.console.print()
                ui.console.print(Text(f"▸ Вы: {text}", style="bold cyan"))
            else:
                ui.show_info(f"\n▸ Вы: {text}")
        elif kind == "tools":
            ui.show_info(f"  {text}")
        else:
            ui.show_answer(text, already_streamed=False)


def show_models_status(ui: VazirUI, router: ModelRouter) -> List[dict]:
    ready_rows, missing_notes = router.model_table_data()
    active = router.active_model_label() if router.active_model else "auto"
    fallback_tag = "on" if router.allow_fallback else "off"
    title = f"Модели · режим: {router.selection_mode} · активная: {active} · fallback: {fallback_tag}"
    if _HAS_RICH and ui.console is not None:
        table_rows = [
            [r["idx"], r["model"], r["provider"], r["name"], r["tier"], r["status"]]
            for r in ready_rows
        ]
        if table_rows:
            render_table(
                ui,
                title,
                [
                    ("#", "dim"),
                    ("Модель", "bold cyan"),
                    ("Провайдер", ""),
                    ("Профиль", "dim"),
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
            prof = f", профиль: {r['name']}" if r["name"] != r["model"] else ""
            ui.show_info(f"  {r['idx']}. {r['model']} ({r['provider']}{prof}) [{r['tier']}, {r['status']}]")
        if missing_notes:
            ui.show_info("  Нет API-ключей: " + ", ".join(missing_notes))
    return ready_rows


_SETTING_ENUMS: dict[str, Tuple[str, ...]] = {
    "submit_key": ("enter", "ctrl+enter"),
    "selection_mode": MODEL_SELECTION_MODES,
    "thinking_level": THINKING_LEVELS,
    "active_prompt": PROMPT_MODES,
}


def settings_tabs_spec(cfg: VazirConfig, router: ModelRouter, confirm_edits: bool) -> List[Tuple[str, List[Tuple[str, str, str, str]]]]:
    """Возвращает настройки, сгруппированные по вкладкам для табового UI."""
    return [
        (
            "UI и ввод",
            [
                ("1", "submit_key", cfg.ui.submit_key, "Клавиша отправки (enter | ctrl+enter)"),
                ("2", "auto_save_model", "on" if cfg.ui.auto_save_model else "off", "Автосохранение /model, /mode, /think, /fallback"),
                ("3", "terminal_title", "on" if cfg.ui.terminal_title else "off", "Статус в заголовке окна терминала"),
                ("4", "notify_on_complete", "on" if cfg.ui.notify_on_complete else "off", "Звуковой сигнал по завершении долгой задачи"),
                ("5", "notify_threshold_sec", str(cfg.ui.notify_threshold_sec), "Порог долгой задачи для уведомления (сек)"),
                ("6", "show_logo", "on" if cfg.ui.show_logo else "off", "Показывать логотип при старте REPL"),
            ],
        ),
        (
            "Модели",
            [
                ("7", "allow_fallback", "on" if router.allow_fallback else "off", "Переключение на резервные модели каскада"),
                ("8", "selection_mode", router.selection_mode, "Режим выбора моделей (auto|primary|fast|manual)"),
                ("9", "thinking_level", router.thinking_level, "Глубина рассуждений (auto|off|low|medium|high)"),
                ("10", "cooldown_sec", str(cfg.cooldown_sec), "Cooldown модели после 429/503 (сек)"),
            ],
        ),
        (
            "Бюджет",
            [
                ("11", "max_steps", str(cfg.budget.max_steps), "Максимум шагов агента на задачу"),
                ("12", "max_cost_usd", f"{cfg.budget.max_cost_usd:.2f}", "Лимит бюджета на сессию (USD)"),
                ("13", "budget_warn_ratio", f"{cfg.budget.budget_warn_ratio:.2f}", "Порог предупреждения о бюджете (0.0-1.0)"),
            ],
        ),
        (
            "Проект и промпт",
            [
                ("14", "auto_context_map", "on" if cfg.project.auto_context_map else "off", "Автоподстановка карты проекта в первый запрос"),
                ("15", "auto_lsp_check", "on" if cfg.project.auto_lsp_check else "off", "Автопроверка изменённых файлов через LSP"),
                ("16", "confirm_edits", "on" if confirm_edits else "off", "Подтверждение каждой правки перед записью"),
                ("17", "notes_enabled", "on" if cfg.project.notes_enabled else "off", "Подключать заметки .ai/NOTES.md"),
                ("18", "active_prompt", cfg.prompts.active_prompt, "Режим системного промпта (default | custom)"),
            ],
        ),
    ]


def can_run_settings_tui(ui: VazirUI) -> bool:
    return bool(
        _HAS_PT_APP
        and ui.console is not None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )


def run_settings_tui(
    get_tabs: Callable[[], List[Tuple[str, List[Tuple[str, str, str, str]]]]],
    on_apply: Callable[[str, str], Tuple[bool, str]],
) -> None:
    """Интерактивное табовое меню настроек со стрелками ←/→ и ↑/↓."""
    st = {
        "tab": 0,
        "row": 0,
        "editing": False,
        "edit_val": "",
        "status": "←/→ или Tab — вкладка · ↑/↓ — выбор · Enter/Space — изменить · Esc/q — выход",
        "status_ok": True,
    }

    def _render():
        tabs = get_tabs()
        t_idx = st["tab"] % len(tabs)
        st["tab"] = t_idx
        _, rows = tabs[t_idx]
        if rows:
            st["row"] = st["row"] % len(rows)

        frags: List[Tuple[str, str]] = []
        frags.append(("class:title", " Настройки vazir "))
        frags.append(("", "  "))
        for idx, (t_name, _) in enumerate(tabs):
            if idx == t_idx:
                frags.append(("class:tab-active", f" [{t_name}] "))
            else:
                frags.append(("class:tab", f"  {t_name}  "))
            frags.append(("", " "))
        frags.append(("", "\n" + "─" * 78 + "\n"))

        for r_idx, (_, key, val, desc) in enumerate(rows):
            selected = r_idx == st["row"]
            marker = "▸ " if selected else "  "
            row_style = "class:row-selected" if selected else ""
            val_str = f"[{st['edit_val']}_]" if (selected and st["editing"]) else val
            frags.append((row_style, f"{marker}{key:<22} "))
            frags.append(("class:val-sel" if selected else "class:val", f"{val_str:<14} "))
            frags.append(("class:desc", f"{desc}\n"))

        frags.append(("", "─" * 78 + "\n"))
        st_cls = "class:status-ok" if st["status_ok"] else "class:status-err"
        frags.append((st_cls, f" {st['status']}"))
        return frags

    kb = KeyBindings()

    @kb.add("escape")
    def _(event) -> None:
        if st["editing"]:
            st["editing"] = False
            st["edit_val"] = ""
            st["status"] = "Редактирование отменено."
            st["status_ok"] = True
        else:
            event.app.exit()

    @kb.add("q")
    def _(event) -> None:
        if st["editing"]:
            st["edit_val"] += "q"
        else:
            event.app.exit()

    @kb.add("left")
    @kb.add("s-tab")
    def _(event) -> None:
        if not st["editing"]:
            tabs = get_tabs()
            st["tab"] = (st["tab"] - 1) % len(tabs)
            st["row"] = 0

    @kb.add("right")
    @kb.add("tab")
    def _(event) -> None:
        if not st["editing"]:
            tabs = get_tabs()
            st["tab"] = (st["tab"] + 1) % len(tabs)
            st["row"] = 0

    @kb.add("up")
    def _(event) -> None:
        if not st["editing"]:
            rows = get_tabs()[st["tab"]][1]
            if rows:
                st["row"] = (st["row"] - 1) % len(rows)

    @kb.add("down")
    def _(event) -> None:
        if not st["editing"]:
            rows = get_tabs()[st["tab"]][1]
            if rows:
                st["row"] = (st["row"] + 1) % len(rows)

    def _toggle_or_edit() -> None:
        rows = get_tabs()[st["tab"]][1]
        if not rows:
            return
        _, key, val, _ = rows[st["row"]]
        if val in ("on", "off"):
            ok, msg = on_apply(key, "off" if val == "on" else "on")
            st["status"] = msg
            st["status_ok"] = ok
        elif key in _SETTING_ENUMS:
            choices = _SETTING_ENUMS[key]
            nxt = choices[(choices.index(val) + 1) % len(choices)] if val in choices else choices[0]
            ok, msg = on_apply(key, nxt)
            st["status"] = msg
            st["status_ok"] = ok
        else:
            st["editing"] = True
            st["edit_val"] = val
            st["status"] = f"Введите новое значение для {key} (Enter — сохранить, Esc — отмена)"
            st["status_ok"] = True

    @kb.add("enter")
    def _(event) -> None:
        if st["editing"]:
            rows = get_tabs()[st["tab"]][1]
            if rows:
                _, key, _, _ = rows[st["row"]]
                ok, msg = on_apply(key, st["edit_val"])
                st["status"] = msg
                st["status_ok"] = ok
            st["editing"] = False
            st["edit_val"] = ""
        else:
            _toggle_or_edit()

    @kb.add(" ")
    def _(event) -> None:
        if st["editing"]:
            st["edit_val"] += " "
        else:
            _toggle_or_edit()

    @kb.add("backspace")
    def _(event) -> None:
        if st["editing"]:
            st["edit_val"] = st["edit_val"][:-1]

    @kb.add(Keys.Any)
    def _(event) -> None:
        if st["editing"] and event.data and len(event.data) == 1 and event.data.isprintable():
            st["edit_val"] += event.data

    style = PTStyle.from_dict({
        "title": "bold #7dcfff",
        "tab": "#9aa5ce",
        "tab-active": "bold bg:#243447 #7dcfff",
        "row-selected": "bold bg:#1f2937 #ffffff",
        "val": "#9ece6a",
        "val-sel": "bold #e0af68",
        "desc": "#787c99",
        "status-ok": "#9ece6a",
        "status-err": "bold #f7768e",
    })
    app = Application(
        layout=Layout(HSplit([Window(FormattedTextControl(_render), wrap_lines=False)])),
        key_bindings=kb,
        style=style,
        full_screen=False,
    )
    app.run()
