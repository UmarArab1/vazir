"""Терминальный UI для vazir на базе rich (с fallback на обычный stdout)."""

from __future__ import annotations

import atexit
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from vazir.context.mapper import collect_files, fmt_size, fmt_tokens

try:
    import readline
except ImportError:
    readline = None  # type: ignore[assignment]

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.shortcuts import CompleteStyle
    from prompt_toolkit.styles import Style

    _HAS_PROMPT_TOOLKIT = True
except ImportError:
    _HAS_PROMPT_TOOLKIT = False

try:
    from rich import box
    from rich.cells import cell_len
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.markup import escape as rich_escape
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.syntax import Syntax
    from rich.table import Table
    from rich.text import Text

    HAS_RICH = True
except ImportError:
    HAS_RICH = False
    cell_len = len  # type: ignore[assignment]

    def rich_escape(text: str) -> str:  # type: ignore[misc]
        return text

VAZIR_LOGO = (
    "██╗   ██╗ █████╗ ███████╗██╗██████╗ \n"
    "██║   ██║██╔══██╗╚══███╔╝██║██╔══██╗\n"
    "██║   ██║███████║  ███╔╝ ██║██████╔╝\n"
    "╚██╗ ██╔╝██╔══██║ ███╔╝  ██║██╔══██╗\n"
    " ╚████╔╝ ██║  ██║███████╗██║██║  ██║\n"
    "  ╚═══╝  ╚═╝  ╚═╝╚══════╝╚═╝╚═╝  ╚═╝"
)

VAZIR_MINI_LOGO = (
    " ▀█▄   ▄█▀\n"
    "  ▀█▄ ▄█▀ \n"
    "   ▀███▀  \n"
    "    ▀█▀   "
)


_REPL_COMMAND_ITEMS: Tuple[Tuple[str, str], ...] = (
    ("/help", "Список всех доступных команд"),
    ("/plan", "Режим только чтения / планирования (on/off)"),
    ("/think", "Глубина рассуждений (auto/off/low/medium/high)"),
    ("/compact", "Сжать историю диалога через fast-модель"),
    ("/map", "Карта кодовых файлов проекта"),
    ("/tree", "Дерево всех файлов проекта"),
    ("/changed", "Список изменённых файлов в git"),
    ("/diff", "Цветной git diff рабочей копии (или файла)"),
    ("/read", "Прочитать файл с номерами строк"),
    ("/grep", "Поиск по коду (regex)"),
    ("/notes", "Показать заметки .ai/NOTES.md"),
    ("/note", "Добавить заметку в .ai/NOTES.md"),
    ("/lsp", "Обнаруженные LSP-серверы"),
    ("/undo", "Откатить последнюю задачу агента или один файл"),
    ("/retry", "Откатить последний ход и повторить запрос заново"),
("/resume-turn", "Продолжить прерванный ход с места остановки"),
    ("/restore", "Восстановить файл из чекпоинта"),
    ("/checkpoints", "Список чекпоинтов (или детали чекпоинта по ID)"),
    ("/rewind", "Откат последнего или указанного чекпоинта"),
    ("/review", "Независимое ревью diff субагентом-критиком"),
    ("/adversarial", "Запустить Red Team атаку (/duel) на изменения или файл"),
    ("/duel", "Алиас команды /adversarial"),
    ("/backlog", "Запустить автономное решение тикетов (.ai/tickets/)"),
    ("/tickets", "Алиас команды /backlog"),
("/commit", "Сгенерировать сообщение по staged diff и сделать commit"),
("/release-notes", "Сгенерировать Markdown release notes по git log"),
    ("/exec", "Выполнить команду через ExecutionRunner (алиас: !cmd)"),
    ("/models", "Таблица доступных моделей и статус каскада"),
    ("/model", "Выбрать активную модель или вернуть каскад"),
    ("/mode", "Режим автовыбора моделей (auto/primary/fast/manual)"),
    ("/fallback", "Переключение резервных моделей (on/off)"),
    ("/prompt", "Переключить или задать системный промпт"),
    ("/sessions", "Список сохранённых сессий проекта"),
    ("/session", "Список или загрузка сессии (алиас /load)"),
    ("/load", "Загрузить сессию и показать историю"),
    ("/delete", "Удалить сохранённую сессию по ID или номеру"),
    ("/export", "Экспортировать текущую сессию в .md, .json или .html"),
    ("/history", "Показать историю сообщений текущей сессии"),
    ("/new", "Создать новую сессию"),
    ("/confirm-edits", "Подтверждение каждой правки перед записью"),
    ("/access", "Уровень доступа агента (repo/host-read/full-control)"),
    ("/setup", "Мастер первой настройки API-ключей, моделей и CLI"),
    ("/settings", "Меню настроек CLI, ввода, бюджета и моделей"),
    ("/skills", "Список обнаруженных навыков (SKILL.md)"),
    ("/mcp", "Статус, перезагрузка или импорт MCP-серверов"),
    ("/extensions", "Управление расширениями и пользовательскими командами"),
    ("/doctor", "Диагностика конфигов, ключей, Ollama и LSP"),
    ("/copy", "Скопировать последний ответ модели в буфер обмена"),
    ("/tasks", "Активные фоновые задачи (stop/logs)"),
    ("/untaint", "Сбросить флаг недоверенного веб-контента [TAINT]"),
    ("/split", "Разбить большую задачу на тикеты .ai/tickets/*.md"),
("/remote", "SSH-профили (.vazir/hosts.json) и команды на сервере"),
("/web", "Запустить Web UI с текущей сессией и возвратом в CLI"),
    ("/cost", "Статистика шагов, токенов и стоимости по моделям"),
    ("/clear", "Очистить историю диалога (/undo сохраняются)"),
    ("/config", "Пути к конфигурационным файлам"),
    ("/exit", "Выход из vazir"),
    ("/quit", "Выход из vazir"),
)
_REPL_COMMANDS: tuple[str, ...] = tuple(cmd for cmd, _ in _REPL_COMMAND_ITEMS)


class VazirUI:
    """Отделяет терминальный вывод и ввод пользователя от бизнес-логики."""

    def __init__(
        self,
        *,
        force_plain: bool = False,
        enable_history: bool = True,
        root: Optional[Path] = None,
        submit_key: str = "enter",
        terminal_title: bool = True,
        notify_on_complete: bool = True,
        notify_threshold_sec: int = 15,
    ) -> None:
        self.force_plain = bool(force_plain)
        self.use_rich = HAS_RICH and not self.force_plain
        self.console = Console() if self.use_rich else None
        self.root = root.resolve() if root is not None else None
        self._enable_history = enable_history
        self.submit_key = submit_key
        self.terminal_title = terminal_title
        self.notify_on_complete = notify_on_complete
        self.notify_threshold_sec = notify_threshold_sec
        self._lock = threading.RLock()
        self._streaming = False
        self._streamed_any = False
        self._stream_buf: List[str] = []
        self._thinking_stream = False
        self._thinking_buf: List[str] = []
        self._status: Optional[Any] = None
        self._pt_session: Optional[Any] = None
        self._file_cache: List[Tuple[str, str]] = []
        self._file_cache_ts: float = 0.0
        self._custom_commands: List[Tuple[str, str]] = []
        self._arg_completer: Optional[Callable[[str, str], List[Tuple[str, str, str]]]] = None
        self._on_shift_tab: Optional[Callable[[], None]] = None
        self._completer_matches: List[str] = []
        self._prompt_ctx: dict[str, Any] = {}
        self._trusted_commands: set[str] = set()
        self._history_path = Path.home() / ".vazir_history"
        if enable_history:
            self._init_readline()

    def configure(self, ui_cfg: Any) -> None:
        with self._lock:
            sk = str(getattr(ui_cfg, "submit_key", self.submit_key) or "enter").lower()
            if sk in ("enter", "ctrl+enter") and sk != self.submit_key:
                self.submit_key = sk
                self._pt_session = None
            self.terminal_title = bool(getattr(ui_cfg, "terminal_title", self.terminal_title))
            self.notify_on_complete = bool(getattr(ui_cfg, "notify_on_complete", self.notify_on_complete))
            self.notify_threshold_sec = int(getattr(ui_cfg, "notify_threshold_sec", self.notify_threshold_sec))

    def notify_if_needed(self, elapsed_sec: float) -> None:
        if (
            self.notify_on_complete
            and elapsed_sec >= max(0, self.notify_threshold_sec)
            and self.console is not None
            and self.console.is_terminal
        ):
            try:
                sys.stdout.write("\a")
                sys.stdout.flush()
            except OSError:
                pass

    def set_terminal_title(self, status: str = "", *, project_name: str = "", model_name: str = "") -> None:
        if not self.terminal_title or self.console is None or not self.console.is_terminal:
            return
        proj = project_name or str(self._prompt_ctx.get("project_name", ""))
        model = model_name or str(self._prompt_ctx.get("model_name", ""))
        parts = ["vazir"]
        if status:
            parts[0] = f"vazir: {status}"
        if proj:
            parts.append(proj)
        if model:
            parts.append(model)
        clean_title = re.sub(r'[\x00-\x1f\x7f]', '', " — ".join(parts))[:80]
        try:
            sys.stdout.write(f"\x1b]0;{clean_title}\x07")
            sys.stdout.flush()
        except OSError:
            pass

    def set_prompt_context(
        self,
        *,
        project_name: str = "",
        session_title: str = "",
        session_id: str = "",
        model_name: str = "",
        selection_mode: str = "auto",
        confirm_edits: bool = False,
        plan_mode: bool = False,
        thinking_level: str = "auto",
        prompt_mode: str = "default",
        session_count: int = 0,
        access_level: str = "repo",
        untrusted_external: bool = False,
        root: Optional[Path] = None,
    ) -> None:
        with self._lock:
            if root is not None:
                new_root = root.resolve()
                if self.root != new_root:
                    self._file_cache.clear()
                    self._file_cache_ts = 0.0
                self.root = new_root
            self._prompt_ctx = {
                "project_name": project_name,
                "session_title": session_title,
                "session_id": session_id,
                "model_name": model_name,
                "selection_mode": selection_mode,
                "confirm_edits": confirm_edits,
                "plan_mode": plan_mode,
                "thinking_level": thinking_level,
                "prompt_mode": prompt_mode,
                "session_count": session_count,
                "access_level": access_level,
                "untrusted_external": untrusted_external,
            }
            if project_name:
                self.set_terminal_title("ready", project_name=project_name, model_name=model_name)

    def set_arg_completer(self, fn: Optional[Callable[[str, str], List[Tuple[str, str, str]]]]) -> None:
        with self._lock:
            self._arg_completer = fn

    def set_shift_tab_handler(self, fn: Optional[Callable[[], None]]) -> None:
        with self._lock:
            self._on_shift_tab = fn

    def set_custom_commands(self, items: List[Tuple[str, str]]) -> None:
        with self._lock:
            self._custom_commands = list(items)

    def invalidate_file_cache(self) -> None:
        with self._lock:
            self._file_cache.clear()
            self._file_cache_ts = 0.0

    def _project_rel_files(self) -> List[Tuple[str, str]]:
        with self._lock:
            if self.root is None:
                return []
            now = time.monotonic()
            if not self._file_cache or (now - self._file_cache_ts) > 5.0:
                entries, _ = collect_files(self.root, all_files=True, max_files=500)
                self._file_cache = [(e.rel, fmt_size(e.size)) for e in entries]
                self._file_cache_ts = now
            return list(self._file_cache)

    def _complete_arg_items(self, cmd: str, prefix: str) -> List[Tuple[str, str, str]]:
        cmd_low = cmd.lower()
        pref_low = prefix.lower()
        static_choices: dict[str, Tuple[Tuple[str, str], ...]] = {
            "/think": (
                ("auto", "Автовыбор по модели"),
                ("off", "Отключить рассуждения"),
                ("low", "Минимальные рассуждения"),
                ("medium", "Средняя глубина"),
                ("high", "Максимальная глубина"),
            ),
            "/mode": (
                ("auto", "Каскад всех моделей"),
                ("smart", "Гибрид: fast на разведку, primary на правки/ошибки"),
                ("primary", "Приоритет основных моделей"),
                ("fast", "Приоритет быстрых моделей"),
                ("manual", "Ручной выбор модели"),
            ),
            "/plan": (("on", "Включить read-only режим"), ("off", "Выключить режим планирования")),
            "/confirm-edits": (("on", "Спрашивать перед каждой правкой"), ("off", "Применять правки без запроса")),
            "/access": (
                ("workspace", "Только каталог проекта (по умолчанию)"),
                ("inspect", "Чтение файлов ОС, службы status, скриншоты"),
                ("full", "Полный контроль процессов, служб и GUI"),
            ),
            "/fallback": (("on", "Разрешить переход на резервные модели"), ("off", "Только выбранная модель")),
            "/mcp": (("import", "Импорт из Claude/Gemini/Codex"), ("reload", "Перезагрузить MCP-серверы")),
            "/extensions": (("add", "Установить расширение"), ("remove", "Удалить расширение"), ("reload", "Перезагрузить")),
            "/export": (("md", "Экспорт диалога в Markdown"), ("json", "Экспорт сессии в JSON"), ("html", "Интерактивный HTML-отчёт")),
            "/history": (("all", "Показать всю историю"), ("10", "Последние 10 сообщений"), ("20", "Последние 20 сообщений")),
            "/prompt": (("default", "Базовый CLI промпт"), ("custom", "Базовый CLI + свой поверх"), ("show", "Показать текущий")),
            "/doctor": (("--ping", "Проверить ответ каждой модели"),),
            "/settings": (
                ("submit_key", "Клавиша отправки (enter | ctrl+enter)"),
                ("auto_save_model", "Автосохранение выбранной модели (on/off)"),
                ("terminal_title", "Статус в заголовке терминала (on/off)"),
                ("notify_on_complete", "Звуковой сигнал после долгой задачи (on/off)"),
                ("notify_threshold_sec", "Порог долгой задачи в секундах"),
                ("allow_fallback", "Резервные модели каскада (on/off)"),
                ("selection_mode", "Режим моделей (auto|primary|fast|manual)"),
                ("thinking_level", "Глубина рассуждений (auto|off|low|medium|high)"),
                ("cooldown_sec", "Cooldown модели после 429/503 (сек)"),
                ("max_steps", "Максимум шагов на задачу"),
                ("max_cost_usd", "Лимит стоимости сессии (USD)"),
                ("budget_warn_ratio", "Порог предупреждения о бюджете"),
                ("auto_context_map", "Автокарта проекта (on/off)"),
                ("auto_lsp_check", "LSP-проверка после правок (on/off)"),
                ("confirm_edits", "Подтверждать каждую правку (on/off)"),
                ("notes_enabled", "Подключать .ai/NOTES.md (on/off)"),
                ("active_prompt", "Системный промпт (default|custom)"),
            ),
        }
        if cmd_low in static_choices:
            return [
                (val, f"{val:<18}", desc)
                for val, desc in static_choices[cmd_low]
                if val.startswith(pref_low)
            ]
        if cmd_low in ("/read", "/diff", "/restore", "/undo"):
            files = self._project_rel_files()
            starts = [(rel, rel, size_s) for rel, size_s in files if rel.lower().startswith(pref_low)]
            contains = [
                (rel, rel, size_s)
                for rel, size_s in files
                if pref_low in rel.lower() and not rel.lower().startswith(pref_low)
            ]
            return (starts + contains)[:30]
        if self._arg_completer is not None:
            return self._arg_completer(cmd_low, prefix)
        return []

    def _complete_items(self, text: str) -> List[Tuple[str, str, str]]:
        """Возвращает [(insert_text, display_label, description), ...] для меню дополнения."""
        if text.startswith("/"):
            if " " not in text:
                all_cmds = [*_REPL_COMMAND_ITEMS, *self._custom_commands]
                seen: set[str] = set()
                items: List[Tuple[str, str, str]] = []
                for cmd, desc in all_cmds:
                    if cmd in seen or not cmd.startswith(text):
                        continue
                    seen.add(cmd)
                    items.append((cmd, f"{cmd:<18}", desc))
                return items
            cmd_part, _, rest = text.partition(" ")
            if " " not in rest:
                return self._complete_arg_items(cmd_part, rest)
            return []
        if text.startswith("@"):
            prefix = text[1:].lower()
            files = self._project_rel_files()
            starts = [(f"@{rel} ", f"@{rel}", size_s) for rel, size_s in files if rel.lower().startswith(prefix)]
            contains = [
                (f"@{rel} ", f"@{rel}", size_s)
                for rel, size_s in files
                if prefix in rel.lower() and not rel.lower().startswith(prefix)
            ]
            return (starts + contains)[:30]
        return []

    def _should_submit_on_enter(self, text: str) -> bool:
        """При ctrl+enter обычные команды (/... и !...) всё равно отправляются по Enter."""
        if self.submit_key != "ctrl+enter":
            return True
        stripped = text.lstrip()
        return stripped.startswith(("/", "!")) and "\n" not in stripped

    def _complete_token(self, text: str) -> List[str]:
        return [insert.rstrip() for insert, _, _ in self._complete_items(text)]

    def _init_readline(self) -> None:
        if readline is None or not sys.stdin.isatty() or _HAS_PROMPT_TOOLKIT or os.name == "nt":
            return
        try:
            readline.set_history_length(500)
            if self._history_path.is_file():
                readline.read_history_file(str(self._history_path))
            readline.set_completer_delims(" \t\n")

            def _completer(text: str, state: int) -> Optional[str]:
                if state == 0:
                    self._completer_matches = self._complete_token(text)
                return self._completer_matches[state] if state < len(self._completer_matches) else None

            readline.set_completer(_completer)
            readline.parse_and_bind("tab: complete")
            atexit.register(self._save_history)
        except OSError:
            pass

    def _ensure_pt_session(self) -> Optional[Any]:
        if (
            not _HAS_PROMPT_TOOLKIT
            or not self._enable_history
            or self.console is None
            or not sys.stdin.isatty()
            or not sys.stdout.isatty()
        ):
            return None
        if self._pt_session is None:
            ui_ref = self
            kb = KeyBindings()

            @kb.add("tab")
            def _(event) -> None:
                buf = event.current_buffer
                st = buf.complete_state
                if st is not None:
                    if st.current_completion is not None:
                        buf.apply_completion(st.current_completion)
                    elif len(st.completions) == 1:
                        buf.apply_completion(st.completions[0])
                    else:
                        buf.complete_next()
                else:
                    buf.start_completion(select_first=True)

            @kb.add("enter")
            def _(event) -> None:
                buf = event.current_buffer
                st = buf.complete_state
                if st is not None and st.current_completion is not None:
                    buf.apply_completion(st.current_completion)
                elif ui_ref._should_submit_on_enter(buf.text):
                    if buf.document.text_before_cursor.endswith("\\") and not buf.document.text_after_cursor:
                        buf.delete_before_cursor(1)
                        buf.insert_text("\n")
                    else:
                        buf.validate_and_handle()
                else:
                    buf.insert_text("\n")

            @kb.add("escape", "enter")
            def _(event) -> None:
                buf = event.current_buffer
                if ui_ref.submit_key == "ctrl+enter":
                    buf.validate_and_handle()
                else:
                    buf.insert_text("\n")

            @kb.add("c-j")
            def _(event) -> None:
                buf = event.current_buffer
                if ui_ref.submit_key == "ctrl+enter":
                    buf.validate_and_handle()
                else:
                    buf.insert_text("\n")

            @kb.add("s-tab")
            def _(event) -> None:
                if ui_ref._on_shift_tab is not None:
                    ui_ref._on_shift_tab()

            @kb.add("escape")
            def _(event) -> None:
                buf = event.current_buffer
                if buf.complete_state is not None:
                    buf.cancel_completion()

            class _ReplCompleter(Completer):
                def get_completions(self, document, complete_event):
                    before = document.text_before_cursor
                    m_cmd = re.match(r'^\s*(/[^\s]*)$', before)
                    if m_cmd:
                        word = m_cmd.group(1)
                        for insert, label, desc in ui_ref._complete_items(word):
                            yield Completion(
                                insert,
                                start_position=-len(word),
                                display=label,
                                display_meta=desc,
                            )
                        return
                    m_arg = re.match(r'^\s*(/[a-zA-Z_-]+)\s+([^\s]*)$', before)
                    if m_arg:
                        cmd_tok, arg_pref = m_arg.group(1), m_arg.group(2)
                        for insert, label, desc in ui_ref._complete_items(f"{cmd_tok} {arg_pref}"):
                            yield Completion(
                                insert,
                                start_position=-len(arg_pref),
                                display=label,
                                display_meta=desc,
                            )
                        return
                    m_file = re.search(r'(?:^|\s)(@([^\s@]*))$', before)
                    if m_file:
                        word = m_file.group(1)
                        for insert, label, desc in ui_ref._complete_items(word):
                            yield Completion(
                                insert,
                                start_position=-len(word),
                                display=label,
                                display_meta=desc,
                            )

            def _bottom_toolbar():
                ctx = ui_ref._prompt_ctx
                if ctx.get("plan_mode"):
                    mode_tag = "PLAN (read-only)"
                elif ctx.get("confirm_edits"):
                    mode_tag = "CONFIRM-EDITS"
                else:
                    mode_tag = "NORMAL"
                access_map = {"repo": "WORKSPACE", "host-read": "INSPECT", "full-control": "FULL"}
                access_raw = access_map.get(str(ctx.get("access_level", "repo") or "repo").lower(), str(ctx.get("access_level", "repo")).upper())
                access_tag = f"[{access_raw}]"
                if ui_ref.submit_key == "ctrl+enter":
                    keys_hint = "Ctrl+Enter/Alt+Enter — отправить · Enter — новая строка"
                else:
                    keys_hint = "Enter — отправить · Alt+Enter / \\ — новая строка"
                frags: List[Tuple[str, str]] = [
                    ("", f" [{mode_tag}] "),
                    ("class:toolbar-access", f"{access_tag} "),
                ]
                if ctx.get("untrusted_external"):
                    frags.append(("class:toolbar-taint", "[TAINT] "))
                frags.append(("", f"(Shift+Tab) · {keys_hint} · !cmd — shell "))
                return frags

            pt_style = Style.from_dict({
                "completion-menu": "bg:default",
                "completion-menu.completion": "bg:default #cbd5e1",
                "completion-menu.completion.current": "bg:#243447 #7dcfff bold",
                "completion-menu.meta.completion": "bg:default #6b7280",
                "completion-menu.meta.completion.current": "bg:#243447 #cbd5e1",
                "scrollbar.background": "bg:default",
                "scrollbar.button": "bg:#565f89",
                "bottom-toolbar": "bg:default #6b7280",
                "toolbar-access": "bg:default #7dcfff bold",
                "toolbar-taint": "bg:default #f7768e bold",
            })

            self._pt_session = PromptSession(
                history=FileHistory(str(self._history_path)),
                completer=_ReplCompleter(),
                complete_style=CompleteStyle.COLUMN,
                complete_while_typing=True,
                multiline=True,
                reserve_space_for_menu=0,
                bottom_toolbar=_bottom_toolbar,
                key_bindings=kb,
                style=pt_style,
            )
        return self._pt_session

    def _save_history(self) -> None:
        if readline is None:
            return
        try:
            readline.write_history_file(str(self._history_path))
        except OSError:
            pass

    def show_banner(
        self,
        version: str,
        project_name: str,
        config_path: Optional[str] = None,
        *,
        model_name: str = "",
        session_count: int = 0,
        prompt_mode: str = "default",
    ) -> None:
        with self._lock:
            if self.console is not None:
                info = Text()
                info.append(f"vazir CLI v{version}\n", style="bold white")
                info.append(f"проект: {project_name}", style="dim")
                if model_name:
                    info.append(f" · модель: {model_name}", style="cyan")
                info.append("\n")
                p_label = "CLI+свой" if prompt_mode == "custom" else "CLI"
                sess_hint = f"{session_count} (/sessions, /load)" if session_count else "0"
                info.append(f"промпт: {p_label} · сессий: {sess_hint}", style="dim")
                if config_path:
                    info.append(f"\nконфиг: {config_path}", style="dim")
                if _HAS_PROMPT_TOOLKIT or os.name != "nt":
                    info.append("\nподсказки: @файл · / команды (↑↓, Tab) · /help", style="dim")
                else:
                    info.append("\nподсказки: @файл · /help · pip install prompt_toolkit для меню /команд", style="dim")

                grid = Table.grid(padding=(0, 3))
                grid.add_column()
                grid.add_column()
                grid.add_row(Text(VAZIR_MINI_LOGO, style="bold cyan"), info)
                self.console.print()
                self.console.print(grid)
                self.console.print()
            else:
                subtitle = f"v{version} | проект: {project_name}"
                if config_path:
                    subtitle += f" | конфиг: {config_path}"
                print(VAZIR_LOGO)
                print(f"vazir {subtitle}")
                print("Введите задачу, @файл для контекста или /help для списка команд (/exit — выход).")

    def prompt_input(self, prompt_text: str = "vazir> ") -> str:
        with self._lock:
            self.stop_thinking()
            self.end_thinking_stream()
            if self._streaming:
                self.end_stream()
            self._streamed_any = False
            pt = None
            if self.console is not None and prompt_text == "vazir> ":
                ctx = self._prompt_ctx
                project_name = str(ctx.get("project_name", "")) or "~"
                session_title = str(ctx.get("session_title", "")) or "новая сессия"
                session_id = str(ctx.get("session_id", ""))
                model_name = str(ctx.get("model_name", "")) or "auto"
                selection_mode = str(ctx.get("selection_mode", "auto"))
                confirm_edits = bool(ctx.get("confirm_edits", False))
                plan_mode = bool(ctx.get("plan_mode", False))
                thinking_level = str(ctx.get("thinking_level", "auto"))
                prompt_mode = str(ctx.get("prompt_mode", "default"))
                session_count = int(ctx.get("session_count", 0))

                p_label = "CLI+свой" if prompt_mode == "custom" else "CLI"
                sess_label = f"{session_title[:24]} ({session_id[-6:]})" if session_id else f"новая · всего {session_count}"
                access_raw_k = str(ctx.get("access_level", "repo") or "repo").lower()
                access_level = {"repo": "WORKSPACE", "host-read": "INSPECT", "full-control": "FULL"}.get(access_raw_k, access_raw_k.upper())
                untrusted = bool(ctx.get("untrusted_external", False))
                status = Text()
                status.append("─ ", style="bright_black")
                if plan_mode:
                    status.append("[PLAN] ", style="bold yellow")
                access_style = "bold red" if access_level == "FULL" else ("bold yellow" if access_level == "INSPECT" else "bold cyan")
                status.append(f"[{access_level}] ", style=access_style)
                if untrusted:
                    status.append("[TAINT] ", style="bold red")
                status.append(project_name, style="bold")
                status.append(" · ", style="dim")
                status.append(f"{model_name} ({selection_mode})", style="cyan")
                if thinking_level != "auto":
                    status.append(f" · think:{thinking_level}", style="magenta")
                status.append(" · ", style="dim")
                status.append(sess_label, style="dim")
                status.append(f" · промпт: {p_label}", style="dim")
                if confirm_edits:
                    status.append(" · confirm-edits: ON", style="yellow")
                self.console.print()
                self.console.print(status)
                pt = self._ensure_pt_session()

        if self.console is not None and prompt_text == "vazir> ":
            if pt is not None:
                line = pt.prompt("❯ ").strip()
            else:
                line = self.console.input("[bold cyan]❯ [/bold cyan]").strip()
        elif self.console is not None:
            line = self.console.input(f"\n[bold cyan]{rich_escape(prompt_text)}[/bold cyan]").strip()
        else:
            line = input(f"\n{prompt_text}").strip()
        if line:
            self._save_history()
        return line

    def confirm_command(self, cmd: str) -> bool:
        cmd_key = cmd.strip()
        tainted = bool(self._prompt_ctx.get("untrusted_external", False))
        if not tainted and cmd_key in self._trusted_commands:
            return True
        with self._lock:
            self.stop_thinking()
            self.end_thinking_stream()
            if self._streaming:
                self.end_stream()
            if self.console is not None:
                self.console.print()
                self.console.print(
                    Panel(
                        Text(cmd, style="bold"),
                        title="⚠ Команда не входит в список доверенных",
                        title_align="left",
                        border_style="red" if tainted else "yellow",
                        box=box.ROUNDED,
                        padding=(0, 1),
                    )
                )
            else:
                self.show_warning(f"Команда не входит в список доверенных: '{cmd}'")
            if tainted:
                self.show_warning(
                    "Сессионное доверие отключено: обнаружен внешний непроверенный веб-контент"
                )
        prompt_rich = (
            "[bold yellow]Разрешить запуск? \\[y] да / \\[n] нет: [/bold yellow]"
            if tainted
            else "[bold yellow]Разрешить запуск? \\[y] да / \\[n] нет / \\[s] всегда для этой команды в сессии: [/bold yellow]"
        )
        prompt_plain = (
            "Разрешить запуск? [y] да / [n] нет: "
            if tainted
            else "Разрешить запуск? [y] да / [n] нет / [s] всегда для этой команды в сессии: "
        )
        try:
            if self.console is not None:
                choice = self.console.input(prompt_rich)
            else:
                choice = input(prompt_plain)
        except (EOFError, KeyboardInterrupt):
            return False
        val = choice.strip().lower()
        if val in ("s", "session", "всегда"):
            if tainted:
                self.show_warning(
                    "Сессионное доверие отключено: обнаружен внешний непроверенный веб-контент"
                )
                return False
            self._trusted_commands.add(cmd_key)
            return True
        return val in ("y", "yes", "д", "да")

    def ask_user(self, question: str, options: List[str]) -> str:
        """Задаёт пользователю уточняющий вопрос с опциональным списком вариантов."""
        with self._lock:
            self.stop_thinking()
            self.end_thinking_stream()
            if self._streaming:
                self.end_stream()
            if self.console is not None:
                body = Text(question, style="bold")
                if options:
                    body.append("\n")
                    for idx, opt in enumerate(options, 1):
                        body.append(f"\n  {idx}. {opt}", style="cyan")
                self.console.print()
                self.console.print(
                    Panel(
                        body,
                        title="? Вопрос от агента",
                        title_align="left",
                        border_style="cyan",
                        box=box.ROUNDED,
                        padding=(0, 1),
                    )
                )
            else:
                print(f"\n? {question}")
                for idx, opt in enumerate(options, 1):
                    print(f"  {idx}. {opt}")
        try:
            if self.console is not None:
                ans = self.console.input("[bold cyan]Ответ: [/bold cyan]").strip()
            else:
                ans = input("Ответ: ").strip()
        except (EOFError, KeyboardInterrupt):
            return ""
        if options and ans.isdigit():
            num = int(ans)
            if 1 <= num <= len(options):
                return options[num - 1]
        return ans

    def confirm_edit(self, summary: str, diff_text: str) -> str:
        """Запрашивает подтверждение правки файла: 'allow' | 'skip' | 'allow_all'."""
        with self._lock:
            self.stop_thinking()
            self.end_thinking_stream()
            if self._streaming:
                self.end_stream()
            self.show_info(f"\nПодтверждение правки: {summary}")
            if diff_text.strip():
                self.show_diff(diff_text)
        try:
            if self.console is not None:
                choice = self.console.input(
                    "[bold yellow]Применить? \\[y=да / n=пропустить / a=разрешить все]: [/bold yellow]"
                )
            else:
                choice = input("Применить? [y=да / n=пропустить / a=разрешить все]: ")
        except (EOFError, KeyboardInterrupt):
            return "skip"
        val = choice.strip().lower()
        if val in ("a", "all", "все"):
            return "allow_all"
        if val in ("y", "yes", "д", "да"):
            return "allow"
        return "skip"

    def start_thinking(self, message: str = "Думает...") -> None:
        with self._lock:
            if self.console is None or not self.console.is_terminal or self._streaming or self._thinking_stream:
                return
            if self._status is None:
                self._status = self.console.status(f"[dim]{rich_escape(message)}[/dim]", spinner="dots")
                self._status.start()

    def stop_thinking(self) -> None:
        with self._lock:
            if self._status is not None:
                try:
                    self._status.stop()
                except Exception:
                    pass
                self._status = None

    def stream_thinking(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            self.stop_thinking()
            if not self._thinking_stream:
                self._thinking_stream = True
                self._thinking_buf.clear()
                if self.console is not None and self.console.is_terminal:
                    self.console.print()
                    self.console.print(Text("💭 Мысли модели", style="dim italic"))
                else:
                    sys.stdout.write("\n[Мысли модели]\n")
                    sys.stdout.flush()
            self._thinking_buf.append(token)
            if self.console is not None and self.console.is_terminal and not self.console.legacy_windows:
                sys.stdout.write(f"\x1b[2;3m{token}\x1b[0m")
            else:
                sys.stdout.write(token)
            sys.stdout.flush()

    def end_thinking_stream(self) -> None:
        with self._lock:
            if self._thinking_stream:
                if self._thinking_buf and not "".join(self._thinking_buf).endswith("\n"):
                    sys.stdout.write("\n")
                sys.stdout.flush()
            self._thinking_stream = False
            self._thinking_buf.clear()

    def start_stream(self) -> None:
        with self._lock:
            self.stop_thinking()
            self.end_thinking_stream()
            self._streaming = True
            self._streamed_any = False
            self._stream_buf.clear()
            if self.console is not None and self.console.is_terminal:
                self.console.print()
                self.console.print(Text("◆ vazir", style="bold green"))
            else:
                sys.stdout.write("\n")
                sys.stdout.flush()

    def stream_token(self, token: str) -> None:
        if not token:
            return
        with self._lock:
            if not self._streaming:
                self.start_stream()
            self._streamed_any = True
            self._stream_buf.append(token)
            sys.stdout.write(token)
            sys.stdout.flush()

    @staticmethod
    def _has_markdown(text: str) -> bool:
        stripped = text.lstrip()
        if stripped.startswith(("#", "- ", "* ", "1. ", "> ")):
            return True
        return any(tok in text for tok in ("**", "```", "`", "\n#", "\n- ", "\n* "))

    def end_stream(self) -> None:
        with self._lock:
            if self._streaming:
                raw_text = "".join(self._stream_buf)
                if raw_text and not raw_text.endswith("\n"):
                    sys.stdout.write("\n")
                sys.stdout.flush()
                if (
                    self.console is not None
                    and self.console.is_terminal
                    and not self.console.legacy_windows
                    and raw_text.strip()
                    and self._has_markdown(raw_text)
                ):
                    clean_text = raw_text.replace("\r\n", "\n").replace("\r", "")
                    lines_printed = clean_text[:-1].split("\n") if clean_text.endswith("\n") else clean_text.split("\n")
                    width = max(20, self.console.width)
                    rows = sum(max(1, (cell_len(ln) + width - 1) // width) if ln else 1 for ln in lines_printed)
                    if 1 <= rows <= max(4, self.console.height - 3):
                        sys.stdout.write(f"\x1b[{rows}A\x1b[0J")
                        sys.stdout.flush()
                        self.console.print(Markdown(raw_text))
            self._streaming = False
            self._stream_buf.clear()

    def show_stats(
        self,
        steps: int,
        in_tok: int,
        out_tok: int,
        cost_usd: float,
        model: str = "",
        *,
        cached_tok: int = 0,
        thinking_tok: int = 0,
    ) -> None:
        with self._lock:
            self.stop_thinking()
            parts = []
            if model:
                parts.append(model)
            in_str = f"↑{fmt_tokens(in_tok)}"
            if cached_tok > 0:
                in_str += f" ({fmt_tokens(cached_tok)} cache)"
            out_str = f"↓{fmt_tokens(out_tok)}"
            if thinking_tok > 0:
                out_str += f" ({fmt_tokens(thinking_tok)} think)"
            parts.extend([
                f"шагов {steps}",
                f"{in_str} {out_str}",
                f"${cost_usd:.4f}",
            ])
            line = " · ".join(parts)
            if self.console is not None:
                self.console.print(Rule(title=rich_escape(line), style="dim", align="right"))
            else:
                print(f"[{line}]")

    def show_answer(self, text: str, *, already_streamed: bool = False) -> None:
        with self._lock:
            self.stop_thinking()
            self.end_thinking_stream()
            if already_streamed:
                had_stream = self._streamed_any
                self.end_stream()
                self._streamed_any = False
                if had_stream or not text:
                    return
            if not text:
                return
            if self.console is not None:
                self.console.print()
                self.console.print(Text("◆ vazir", style="bold green"))
                self.console.print(Markdown(text))
            else:
                print(f"\n{text}")

    def show_info(self, text: str) -> None:
        with self._lock:
            self.stop_thinking()
            if self.console is not None:
                self.console.print(text, markup=False, highlight=False)
            else:
                try:
                    print(text)
                except UnicodeEncodeError:
                    enc = getattr(sys.stdout, "encoding", None) or "ascii"
                    print(text.encode(enc, errors="replace").decode(enc, errors="replace"))

    def show_warning(self, text: str) -> None:
        with self._lock:
            self.stop_thinking()
            if self.console is not None:
                msg = Text()
                msg.append("! ", style="bold yellow")
                msg.append(text, style="yellow")
                self.console.print(msg)
            else:
                print(f"! {text}")

    def show_error(self, text: str) -> None:
        with self._lock:
            self.stop_thinking()
            if self.console is not None:
                msg = Text()
                msg.append("✗ ", style="bold red")
                msg.append(text, style="red")
                self.console.print(msg)
            else:
                print(f"✗ {text}")

    @staticmethod
    def _truncate_new_file_diff(diff_text: str) -> str:
        lines = diff_text.splitlines()
        if len(lines) <= 30:
            return diff_text
        is_new = any(ln.startswith("new file mode") or ln.strip() == "--- /dev/null" for ln in lines[:10])
        target_file = ""
        for ln in lines[:10]:
            if ln.startswith("+++ "):
                raw_p = ln[4:].strip()
                if raw_p.startswith("b/"):
                    raw_p = raw_p[2:]
                if raw_p and raw_p != "/dev/null":
                    target_file = raw_p
                    break
        if not is_new:
            # Для compute_diff(old="", new=..., path) заголовок может быть '--- a/file' без единой '-' строки тела.
            body_lines = [ln for ln in lines if not ln.startswith(("---", "+++", "@@", "diff ", "index "))]
            is_new = bool(body_lines) and all(ln.startswith("+") for ln in body_lines)
        if not is_new:
            return diff_text
        header: List[str] = []
        body: List[str] = []
        for ln in lines:
            if not body and ln.startswith(("diff ", "index ", "new file mode", "---", "+++", "@@")):
                header.append(ln)
            else:
                body.append(ln)
        if len(body) <= 30:
            return diff_text
        remaining = len(body) - 20
        hint_file = target_file or "<file>"
        shown = header + body[:20] + [f"... ещё {remaining} строк (см. /read {hint_file})"]
        return "\n".join(shown)

    def show_diff(self, diff_text: str) -> None:
        if not diff_text.strip():
            return
        display_diff = self._truncate_new_file_diff(diff_text)
        with self._lock:
            self.stop_thinking()
            if self.console is not None:
                syntax = Syntax(
                    display_diff,
                    "diff",
                    theme="monokai",
                    word_wrap=False,
                    background_color="default",
                )
                self.console.print(
                    Panel(
                        syntax,
                        title="Изменения (diff)",
                        title_align="left",
                        border_style="blue",
                        box=box.ROUNDED,
                        padding=(0, 1),
                    )
                )
            else:
                print(display_diff)

    def show_code(self, text: str, language: str = "text", title: str = "") -> None:
        with self._lock:
            self.stop_thinking()
            if self.console is not None:
                syntax = Syntax(
                    text,
                    language,
                    theme="monokai",
                    word_wrap=False,
                    line_numbers=True,
                    background_color="default",
                )
                if title:
                    self.console.print(
                        Panel(
                            syntax,
                            title=rich_escape(title),
                            title_align="left",
                            border_style="blue",
                            box=box.ROUNDED,
                            padding=(0, 1),
                        )
                    )
                else:
                    self.console.print(syntax)
            else:
                if title:
                    print(f"=== {title} ===")
                print(text)

    def show_event(self, kind: str, message: str) -> None:
        with self._lock:
            if kind == "thinking_start":
                self.start_thinking(message or "Думает...")
                return
            if kind == "thinking_end":
                self.stop_thinking()
                return
            if kind == "thinking_stream_end":
                self.end_thinking_stream()
                return
            if kind == "stream_end":
                self.end_stream()
                return
            if kind == "tool_output":
                return
            if kind == "taint":
                self._prompt_ctx["untrusted_external"] = (message.strip() not in ("0", "false", "off", ""))
                return

            self.stop_thinking()
            self.end_thinking_stream()
            if self._streaming:
                self.end_stream()

            if kind in ("tool_call", "tool_result", "verify_retry"):
                self._streamed_any = False

            if kind == "diff":
                self.invalidate_file_cache()
                self.show_diff(message)
                return

            if kind == "tool_result" and any(
                tag in message for tag in ("Готово:", "Перемещение", "Удаление")
            ):
                self.invalidate_file_cache()

            if kind == "plan" and message.strip():
                if "\n" not in message.strip():
                    if self.console is not None:
                        self.console.print(Text(f"  {message.strip()}", style="cyan"))
                    else:
                        print(f"  {message.strip()}")
                    return
                if self.console is not None:
                    self.console.print(
                        Panel(
                            Text(message),
                            title="План задачи",
                            title_align="left",
                            border_style="cyan",
                            box=box.ROUNDED,
                            padding=(0, 1),
                        )
                    )
                else:
                    print(f"[План]\n{message}")
                return

            if kind == "verify" and "\n" in message.strip():
                if self.console is not None:
                    self.console.print(
                        Panel(
                            Text(message.strip()),
                            title="Проверка (verify)",
                            title_align="left",
                            border_style="magenta",
                            box=box.ROUNDED,
                            padding=(0, 1),
                        )
                    )
                else:
                    print(f"[verify]\n{message.strip()}")
                return

            if kind == "cmd_line":
                if self.console is not None:
                    self.console.print(Text(f"  │ {message}", style="dim"))
                else:
                    print(f"  | {message}")
                return

            if kind == "verify_retry":
                short_msg = next((ln.strip() for ln in message.splitlines() if ln.strip()), "")
                display_msg = f"Проверка не прошла — исправление ({short_msg[:70]})" if short_msg else "Проверка не прошла — исправление..."
                if self.console is not None:
                    line = Text("  ")
                    line.append("↻ verify", style="bold yellow")
                    line.append(f"  {display_msg}", style="dim")
                    self.console.print(line)
                else:
                    print(f"  [verify_retry] {display_msg}")
                return

            if kind == "adversarial":
                import json as _adv_json
                try:
                    adv_d = _adv_json.loads(message)
                except ValueError:
                    adv_d = {"message": message}
                st_val = str(adv_d.get("status", "") or "")
                phase_val = str(adv_d.get("phase", "") or "")
                msg_val = str(adv_d.get("message", "") or "")
                if st_val == "hardened":
                    tag, style = "✓ HARDENED", "green"
                elif st_val == "breached":
                    tag, style = "⚠ VULNERABILITY DETECTED", "red"
                elif phase_val == "attack":
                    tag, style = "RED TEAM: ATTACK", "red"
                elif phase_val == "defense":
                    tag, style = "BLUE TEAM: DEFENSE", "blue"
                else:
                    tag, style = "adversarial", "magenta"
                if self.console is not None:
                    line = Text("  ")
                    line.append(f"[{tag}]", style=f"bold {style}")
                    if msg_val:
                        line.append(f"  {msg_val}", style="dim")
                    self.console.print(line)
                else:
                    print(f"  [{tag}] {msg_val}")
                return

            if self.console is not None:
                if kind == "tool_result" and (": FAIL" in message or message.endswith("FAIL")):
                    icon, style = ("✗", "red")
                else:
                    icon, style = {
                        "tool_call": ("▸", "cyan"),
                        "tool_result": ("✓", "green"),
                        "subagent": ("↳", "blue"),
                        "verify": ("⚡", "magenta"),
                        "budget": ("!", "yellow"),
                        "limit": ("⚠", "yellow"),
                        "cancelled": ("!", "yellow"),
                    }.get(kind, ("·", "dim"))
                line = Text("  ")
                line.append(f"{icon} {kind}", style=f"bold {style}" if style != "dim" else "dim")
                if message:
                    line.append(f"  {message}", style="dim")
                self.console.print(line)
            else:
                print(f"  [{kind}] {message}")