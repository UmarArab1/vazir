"""Точка входа vazir: интерактивный REPL/TUI на rich и автономный одноразовый запуск."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from vazir import __version__
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError
from vazir.context.mapper import (
    GitDetector,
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
    save_cli_config,
    save_models_config,
    save_prompts_config,
)
from vazir.core.doctor import format_doctor_report, run_doctor
from vazir.core.safety import SafetyManager
from vazir.core.security import resolve_inside
from vazir.core.sessions import (
    SessionManager,
    SessionRecord,
    extract_user_prompt_text,
    session_to_state,
    state_to_session,
)
from vazir.tools.fs import grep, read_file
from vazir.tools.lsp import LSPManager
from vazir.tools.mcp import import_external_mcp_configs
from vazir.tools.runner import ExecutionRunner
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
            ("/checkpoints", "список чекпоинтов для /rewind"),
            ("/rewind [id] [path]", "откат последнего/указанного чекпоинта или файла"),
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
            ("/doctor [--ping]", "диагностика конфигов, ключей, Ollama, LSP и пинг моделей"),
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


def _parse_bool_arg(raw: str) -> Optional[bool]:
    low = raw.strip().lower()
    if low in ("on", "1", "true", "yes", "да"):
        return True
    if low in ("off", "0", "false", "no", "нет"):
        return False
    return None


def _settings_rows(cfg: VazirConfig, router: ModelRouter, loop: AgentLoop) -> List[Tuple[str, str, str, str]]:
    """Возвращает [(idx, key, value, description), ...] для меню /settings."""
    return [
        ("1", "submit_key", cfg.ui.submit_key, "Клавиша отправки (enter | ctrl+enter)"),
        ("2", "auto_save_model", "on" if cfg.ui.auto_save_model else "off", "Автосохранение /model, /mode, /think, /fallback"),
        ("3", "terminal_title", "on" if cfg.ui.terminal_title else "off", "Статус в заголовке окна терминала"),
        ("4", "notify_on_complete", "on" if cfg.ui.notify_on_complete else "off", "Звуковой сигнал по завершении долгой задачи"),
        ("5", "notify_threshold_sec", str(cfg.ui.notify_threshold_sec), "Порог долгой задачи для уведомления (сек)"),
        ("6", "show_logo", "on" if cfg.ui.show_logo else "off", "Показывать логотип при старте REPL"),
        ("7", "allow_fallback", "on" if router.allow_fallback else "off", "Переключение на резервные модели каскада"),
        ("8", "selection_mode", router.selection_mode, "Режим выбора моделей (auto|primary|fast|manual)"),
        ("9", "thinking_level", router.thinking_level, "Глубина рассуждений (auto|off|low|medium|high)"),
        ("10", "cooldown_sec", str(cfg.cooldown_sec), "Cooldown модели после 429/503 (сек)"),
        ("11", "max_steps", str(cfg.budget.max_steps), "Максимум шагов агента на задачу"),
        ("12", "max_cost_usd", f"{cfg.budget.max_cost_usd:.2f}", "Лимит бюджета на сессию (USD)"),
        ("13", "budget_warn_ratio", f"{cfg.budget.budget_warn_ratio:.2f}", "Порог предупреждения о бюджете (0.0-1.0)"),
        ("14", "auto_context_map", "on" if cfg.project.auto_context_map else "off", "Автоподстановка карты проекта в первый запрос"),
        ("15", "auto_lsp_check", "on" if cfg.project.auto_lsp_check else "off", "Автопроверка изменённых файлов через LSP"),
        ("16", "confirm_edits", "on" if loop.confirm_edits else "off", "Подтверждение каждой правки перед записью"),
        ("17", "notes_enabled", "on" if cfg.project.notes_enabled else "off", "Подключать заметки .ai/NOTES.md"),
        ("18", "active_prompt", cfg.prompts.active_prompt, "Режим системного промпта (default | custom)"),
    ]


def _apply_setting(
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
    k = key.strip().lower()
    v = val.strip()
    target_file = "cli"
    if k == "submit_key":
        low = v.lower()
        if low not in ("enter", "ctrl+enter"):
            return False, "Допустимые значения submit_key: enter, ctrl+enter"
        cfg.ui.submit_key = low
        ui.configure(cfg.ui)
    elif k in ("auto_save_model", "terminal_title", "notify_on_complete", "show_logo"):
        b = _parse_bool_arg(v)
        if b is None:
            return False, f"Ожидается on/off для {k}"
        setattr(cfg.ui, k, b)
        ui.configure(cfg.ui)
    elif k in ("notify_threshold_sec", "max_steps", "cooldown_sec"):
        try:
            num = int(v)
        except ValueError:
            return False, f"Ожидается целое число для {k}"
        if k == "notify_threshold_sec":
            cfg.ui.notify_threshold_sec = max(0, num)
            ui.configure(cfg.ui)
        elif k == "max_steps":
            cfg.budget.max_steps = max(1, num)
        else:
            cfg.cooldown_sec = max(0, num)
            router.cooldown_sec = cfg.cooldown_sec
            target_file = "models"
    elif k in ("max_cost_usd", "budget_warn_ratio"):
        try:
            fnum = float(v)
        except ValueError:
            return False, f"Ожидается число для {k}"
        if k == "max_cost_usd":
            cfg.budget.max_cost_usd = max(0.0, fnum)
        else:
            cfg.budget.budget_warn_ratio = max(0.0, min(1.0, fnum))
    elif k == "allow_fallback":
        b = _parse_bool_arg(v)
        if b is None:
            return False, "Ожидается on/off для allow_fallback"
        router.allow_fallback = b
        cfg.allow_fallback = b
        target_file = "models"
    elif k == "selection_mode":
        ok, msg = router.set_selection_mode(v)
        if not ok:
            return False, msg
        cfg.selection_mode = router.selection_mode
        cfg.active_model = router.active_model
        target_file = "models"
    elif k == "thinking_level":
        ok, msg = router.set_thinking_level(v)
        if not ok:
            return False, msg
        cfg.thinking_level = router.thinking_level
        if state is not None:
            state.thinking_level = router.thinking_level
        target_file = "models"
    elif k in ("auto_context_map", "auto_lsp_check", "notes_enabled", "confirm_edits"):
        b = _parse_bool_arg(v)
        if b is None:
            return False, f"Ожидается on/off для {k}"
        setattr(cfg.project, k, b)
        if k == "confirm_edits":
            loop.confirm_edits = b
        if k == "notes_enabled" and state is not None:
            loop.refresh_system_prompt(state)
    elif k == "active_prompt":
        low = v.lower()
        if low not in PROMPT_MODES:
            return False, f"Допустимые значения active_prompt: {', '.join(PROMPT_MODES)}"
        cfg.prompts.active_prompt = low
        if state is not None:
            state.prompt_mode = low
            loop.refresh_system_prompt(state)
        target_file = "prompts"
    else:
        return False, f"Неизвестный параметр настройки: '{key}'"

    if persist:
        if target_file == "models":
            save_models_config(cfg)
        elif target_file == "prompts":
            save_prompts_config(cfg)
        else:
            save_cli_config(cfg)
    return True, f"Настройка {k} = {v}" + (" (сохранено)" if persist else "")


def _resolve_session_record(mgr: SessionManager, query: str) -> Optional[SessionRecord]:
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


def _session_to_markdown(rec: SessionRecord) -> str:
    lines = [f"# Сессия: {rec.title or rec.id}", ""]
    if rec.created_at or rec.updated_at:
        lines.append(f"- ID: `{rec.id}` | Обновлена: `{rec.updated_at or rec.created_at}`")
    lines.append(
        f"- Модель: `{rec.active_model or rec.selection_mode}` | Шаги: {rec.total_steps} | "
        f"Токены: ↑{rec.total_input_tokens} ↓{rec.total_output_tokens} | Стоимость: `${rec.total_cost_usd:.4f}`"
    )
    lines.append("")
    for m in rec.messages:
        role = m.get("role", "")
        content = str(m.get("content", "") or "")
        if role == "user":
            txt = extract_user_prompt_text(content)
            if not txt or txt.startswith("Verification failed."):
                continue
            lines.extend(["## Вы", "", txt, ""])
        elif role == "assistant":
            if content.strip():
                lines.extend(["## vazir", "", content.strip(), ""])
            elif m.get("tool_calls"):
                calls = ", ".join(str(tc.get("name", "")) for tc in (m.get("tool_calls") or []))
                lines.append(f"> Вызов инструментов: `{calls}`")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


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
    persist_model: bool = False,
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
        else:
            rows = [[str(cp["id"]), f"{len(cp['files'])} files", cp["label"] or "—"] for cp in cps]
            _render_table(ui, "Чекпоинты", [("ID", "bold cyan"), ("Файлы", "dim"), ("Метка", "")], rows)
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
        tags = discover_ollama_models(ollama_cfg.base_url if ollama_cfg else None, timeout=0.8)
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
            b = _parse_bool_arg(arg)
            if b is None:
                ui.show_warning("Использование: /fallback [on|off]")
                return True
            router.allow_fallback = b
            cfg.allow_fallback = b
            if persist_model:
                save_models_config(cfg)
            ui.show_info(f"Fallback каскада моделей: {'on' if b else 'off'}")
    elif cmd == "/settings":
        rows_meta = _settings_rows(cfg, router, loop)
        if arg:
            parts = arg.split(None, 1)
            if len(parts) < 2:
                ui.show_warning("Использование: /settings [key value]")
                return True
            ok_s, msg_s = _apply_setting(
                parts[0], parts[1], cfg, router, loop, state, ui, persist=persist_model
            )
            (ui.show_info if ok_s else ui.show_warning)(msg_s)
            return True
        _render_table(
            ui,
            "Настройки vazir (/settings)",
            [("#", "dim"), ("Параметр", "bold cyan"), ("Значение", "green"), ("Описание", "")],
            [[idx, k, v, desc] for idx, k, v, desc in rows_meta],
        )
        if sys.stdin.isatty():
            by_idx = {idx: k for idx, k, _, _ in rows_meta}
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
                ok_s, msg_s = _apply_setting(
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
        _show_session_history(ui, state, limit=8)
    elif cmd == "/delete":
        if not arg:
            ui.show_warning("Использование: /delete <id|№>")
            return True
        mgr = SessionManager(root)
        rec = _resolve_session_record(mgr, arg)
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
        if fmt not in ("md", "json"):
            ui.show_warning("Использование: /export [md|json] [path]")
            return True
        cur_rec = session_ref.get("record") if session_ref else None
        rec_copy = SessionRecord(
            id=cur_rec.id if cur_rec is not None else time.strftime("%Y%m%d_%H%M%S"),
            title=cur_rec.title if cur_rec is not None else "Сессия",
            created_at=cur_rec.created_at if cur_rec is not None else "",
            updated_at=cur_rec.updated_at if cur_rec is not None else "",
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
        else:
            out_path.write_text(_session_to_markdown(rec_copy), encoding="utf-8")
        ui.show_info(f"Сессия экспортирована: {out_path.relative_to(root).as_posix()}")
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
            _render_table(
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
                _render_table(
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
    json_output: bool = False,
) -> int:
    """Выполняет одну задачу автономно из CLI и завершается с кодом возврата."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
    ui.configure(cfg.ui)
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
    if json_output:
        loop.on_event = None
        loop.on_token = None
        loop.on_thinking = None
    t0 = time.monotonic()
    ui.set_terminal_title("thinking...", project_name=root.name, model_name=router.active_model or "")
    try:
        answer, st = loop.run(task)
        if json_output:
            payload = {
                "ok": True,
                "answer": answer,
                "model": st.last_model,
                "steps": st.last_steps,
                "input_tokens": st.last_input_tokens,
                "output_tokens": st.last_output_tokens,
                "cached_tokens": st.last_cached_tokens,
                "thinking_tokens": st.last_thinking_tokens,
                "cost_usd": round(st.last_cost_usd, 6),
                "modified_files": list(st.modified_files),
            }
            print(json.dumps(payload, ensure_ascii=False))
        else:
            ui.show_answer(answer, already_streamed=True)
            ui.show_stats(
                st.last_steps,
                st.last_input_tokens,
                st.last_output_tokens,
                st.last_cost_usd,
                st.last_model,
                cached_tok=st.last_cached_tokens,
                thinking_tok=st.last_thinking_tokens,
            )
            ui.notify_if_needed(time.monotonic() - t0)
        return 0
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
    continue_last: bool = False,
    resume_id: Optional[str] = None,
) -> None:
    """Интерактивная сессия vazir поверх автономного агентного цикла (классический REPL)."""
    cfg = load_config(root, explicit_path=config_path)
    if prompt_mode in PROMPT_MODES:
        cfg.prompts.active_prompt = prompt_mode
    ui.configure(cfg.ui)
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
            opts = [("auto", "auto", "Каскадный автовыбор")]
            opts.extend((r["name"], r["name"], f"{r['provider']} · {r['tier']}") for r in rows)
            return [
                (val, f"{lbl:<22}", desc)
                for val, lbl, desc in opts
                if val.lower().startswith(pref_low) or pref_low in val.lower()
            ]
        if cmd_low in ("/load", "/session", "/delete"):
            items = sess_mgr.list_sessions()
            out: List[Tuple[str, str, str]] = []
            for idx, rec in enumerate(items, 1):
                title_s = rec.title or "Новая сессия"
                if not pref_low or pref_low in rec.id.lower() or pref_low in title_s.lower() or str(idx) == pref_low:
                    out.append((rec.id, f"{idx}. {rec.id}", title_s[:40]))
            return out[:20]
        if cmd_low == "/rewind":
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
            model_name=router.active_model or "auto",
            selection_mode=router.selection_mode,
            confirm_edits=loop.confirm_edits,
            plan_mode=bool(loop.plan_mode or state.plan_mode),
            thinking_level=router.thinking_level,
            prompt_mode=state.prompt_mode or cfg.prompts.active_prompt,
            session_count=len(sess_mgr.list_sessions()),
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
        loop.mcp.close_all()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vazir",
        description="vazir — автономный локальный coding-агент с чекпоинтами, LSP и CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  vazir                         запуск интерактивного CLI\n"
            "  vazir \"добавь тесты\"          одноразовый автономный запуск\n"
            "  vazir doctor --ping           диагностика и проверка ответа моделей\n"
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
    p.add_argument("-c", "--continue", dest="continue_last", action="store_true", help="Продолжить последнюю сессию проекта")
    p.add_argument("--resume", type=str, help="Возобновить сессию по ID или номеру")
    p.add_argument("--json", dest="json_output", action="store_true", help="Машиночитаемый JSON-вывод для одноразового запуска")
    p.add_argument("--ping", action="store_true", help="Проверить доступность моделей реальным запросом (для doctor)")
    p.add_argument("--plain", action="store_true", help="Отключить rich-оформление (чистый текст)")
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
            json_output=args.json_output,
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
        continue_last=args.continue_last,
        resume_id=args.resume,
    )


if __name__ == "__main__":
    main()