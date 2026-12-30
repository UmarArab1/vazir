"""Интерактивный полноэкранный TUI для vazir на базе textual (мышь, стрелки, Tab, сессии слева)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from vazir import __version__
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError, ToolCall
from vazir.core.config import (
    MODEL_SELECTION_MODES,
    VazirConfig,
    save_models_config,
    save_prompts_config,
)
from vazir.core.safety import SafetyManager
from vazir.core.sessions import SessionManager, SessionRecord
from vazir.tools.lsp import LSPManager

try:
    from rich import box
    from rich.console import Group
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.syntax import Syntax
    from rich.table import Table
    from rich.text import Text
    from textual import events, work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import (
        Button,
        Footer,
        Input,
        Label,
        ListItem,
        ListView,
        RichLog,
        Select,
        Static,
        TextArea,
    )

    HAS_TEXTUAL = True
except ImportError:
    HAS_TEXTUAL = False
    App = object  # type: ignore[assignment,misc]
    ModalScreen = object  # type: ignore[assignment,misc]
    ComposeResult = Any  # type: ignore[assignment,misc]
    VazirTextualApp: Any = None
    Binding = lambda *a, **kw: None  # type: ignore[assignment]
    def work(*a, **kw):  # type: ignore[no-redef]
        return lambda fn: fn


_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


def state_to_session(rec: SessionRecord, state: AgentState, router: ModelRouter, cfg: VazirConfig) -> SessionRecord:
    serialized: List[Dict[str, Any]] = []
    for m in state.messages:
        item: Dict[str, Any] = {"role": m.role, "content": m.content}
        if m.tool_call_id:
            item["tool_call_id"] = m.tool_call_id
        if m.name:
            item["name"] = m.name
        if m.tool_calls:
            item["tool_calls"] = [
                {
                    "id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                    "thought_signature": tc.thought_signature,
                }
                for tc in m.tool_calls
            ]
        serialized.append(item)

    first_user = next((m.content for m in state.messages if m.role == "user" and m.content.strip()), "")
    if first_user:
        clean = first_user.splitlines()[-1].strip() or first_user.strip()
        rec.title = (clean[:32] + "...") if len(clean) > 32 else clean
    rec.messages = serialized
    rec.modified_files = list(state.modified_files)
    rec.undo_stack = list(state.undo_stack)
    rec.undo_files = dict(state.undo_files)
    rec.total_cost_usd = state.total_cost_usd
    rec.total_input_tokens = state.total_input_tokens
    rec.total_output_tokens = state.total_output_tokens
    rec.selection_mode = router.selection_mode
    rec.active_model = router.active_model
    rec.prompt_mode = state.prompt_mode or cfg.prompts.active_prompt
    return rec


def session_to_state(rec: SessionRecord, system_prompt: str) -> AgentState:
    messages: List[LLMMessage] = []
    for raw in rec.messages:
        tcalls = [
            ToolCall(
                id=str(tc.get("id", "")),
                name=str(tc.get("name", "")),
                arguments=dict(tc.get("arguments") or {}),
                thought_signature=tc.get("thought_signature"),
            )
            for tc in (raw.get("tool_calls") or [])
        ]
        messages.append(LLMMessage(
            role=str(raw.get("role", "user")),
            content=str(raw.get("content", "")),
            tool_calls=tcalls,
            tool_call_id=raw.get("tool_call_id"),
            name=raw.get("name"),
        ))
    if not messages or messages[0].role != "system":
        messages.insert(0, LLMMessage(role="system", content=system_prompt))
    return AgentState(
        messages=messages,
        modified_files=list(rec.modified_files),
        undo_stack=list(rec.undo_stack),
        undo_files=dict(rec.undo_files),
        prompt_mode=rec.prompt_mode or "default",
        total_cost_usd=rec.total_cost_usd,
        total_input_tokens=rec.total_input_tokens,
        total_output_tokens=rec.total_output_tokens,
    )


def _short_num(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins, secs = divmod(int(seconds), 60)
    return f"{mins}m {secs:02d}s"


if HAS_TEXTUAL:

    class ConfirmCommandModal(ModalScreen[bool]):
        """Модальное окно подтверждения (команды и опасные действия)."""

        CSS = """
        ConfirmCommandModal {
            align: center middle;
            background: $background 75%;
        }
        #confirm-box {
            width: 72;
            max-width: 92%;
            height: auto;
            border: round $warning;
            background: $surface;
            padding: 1 2;
        }
        #confirm-title {
            text-style: bold;
            color: $warning;
        }
        #confirm-sub {
            color: $text-muted;
            margin-top: 0;
        }
        #confirm-cmd-wrap {
            margin-top: 1;
            padding: 1 2;
            background: $background;
            border: solid $surface-lighten-2;
            height: auto;
            max-height: 12;
        }
        #confirm-cmd {
            color: $text;
        }
        #confirm-btns {
            margin-top: 1;
            height: auto;
            align: right middle;
        }
        #confirm-hint {
            width: 1fr;
            color: $text-muted;
            padding-top: 1;
        }
        #confirm-btns Button {
            margin-left: 1;
        }
        """
        BINDINGS = [
            Binding("escape", "deny", "Отмена"),
            Binding("n", "deny", "Нет"),
            Binding("y", "allow", "Да"),
        ]

        def __init__(
            self,
            command: str,
            title: str = "Команда не входит в белый список",
            allow_label: str = "Разрешить",
        ) -> None:
            super().__init__()
            self.command = command
            self.title_text = title
            self.allow_label = allow_label

        def compose(self) -> ComposeResult:
            with Vertical(id="confirm-box"):
                yield Label(f"⚠  {self.title_text}", id="confirm-title")
                yield Label("Проверьте действие перед выполнением:", id="confirm-sub")
                with VerticalScroll(id="confirm-cmd-wrap"):
                    yield Static(Text(self.command), id="confirm-cmd")
                with Horizontal(id="confirm-btns"):
                    yield Label("Y — да · N / Esc — отмена", id="confirm-hint")
                    yield Button("Отмена", id="deny")
                    yield Button(self.allow_label, variant="warning", id="allow")

        def on_mount(self) -> None:
            self.query_one("#deny", Button).focus()

        def action_deny(self) -> None:
            self.dismiss(False)

        def action_allow(self) -> None:
            self.dismiss(True)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            self.dismiss(event.button.id == "allow")

    class PromptEditorModal(ModalScreen[Optional[str]]):
        """Редактор пользовательского системного промпта (сохраняется в prompts.json)."""

        CSS = """
        PromptEditorModal {
            align: center middle;
            background: $background 75%;
        }
        #prompt-box {
            width: 86;
            max-width: 95%;
            height: 26;
            border: round $accent;
            background: $surface;
            padding: 1 2;
        }
        #prompt-header {
            height: auto;
        }
        #prompt-title {
            width: 1fr;
            text-style: bold;
            color: $text;
        }
        #prompt-meta {
            width: auto;
            color: $text-muted;
        }
        #prompt-sub {
            color: $text-muted;
            margin-top: 0;
        }
        #prompt-editor {
            height: 1fr;
            margin-top: 1;
            border: solid $surface-lighten-2;
        }
        #prompt-editor:focus {
            border: solid $accent;
        }
        #prompt-btns {
            margin-top: 1;
            height: auto;
            align: right middle;
        }
        #prompt-hint {
            width: 1fr;
            color: $text-muted;
            padding-top: 1;
        }
        #prompt-btns Button {
            margin-left: 1;
        }
        """
        BINDINGS = [
            Binding("escape", "cancel", "Отмена"),
            Binding("ctrl+s", "save", "Сохранить"),
        ]

        def __init__(self, current_text: str) -> None:
            super().__init__()
            self.current_text = current_text

        def compose(self) -> ComposeResult:
            with Vertical(id="prompt-box"):
                with Horizontal(id="prompt-header"):
                    yield Label("Дополнительный системный промпт", id="prompt-title")
                    yield Label(self._meta_text(self.current_text), id="prompt-meta")
                yield Label("Накладывается поверх базового CLI-промпта (сохраняется в prompts.json)", id="prompt-sub")
                yield TextArea(self.current_text, id="prompt-editor")
                with Horizontal(id="prompt-btns"):
                    yield Label("Ctrl+S — сохранить · Esc — отмена", id="prompt-hint")
                    yield Button("Очистить", id="clear")
                    yield Button("Отмена", id="cancel")
                    yield Button("Сохранить и включить", variant="primary", id="save")

        def on_mount(self) -> None:
            self.query_one("#prompt-editor", TextArea).focus()

        @staticmethod
        def _meta_text(text: str) -> str:
            lines = text.count("\n") + 1 if text else 0
            return f"{lines} стр. · {len(text)} симв."

        def on_text_area_changed(self, event: TextArea.Changed) -> None:
            if event.text_area.id == "prompt-editor":
                self.query_one("#prompt-meta", Label).update(self._meta_text(event.text_area.text))

        def action_cancel(self) -> None:
            self.dismiss(None)

        def action_save(self) -> None:
            self.dismiss(self.query_one("#prompt-editor", TextArea).text)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "save":
                self.action_save()
            elif event.button.id == "clear":
                ta = self.query_one("#prompt-editor", TextArea)
                ta.load_text("")
                ta.focus()
            else:
                self.dismiss(None)

    class SessionListItem(ListItem):
        """Элемент левой панели сессий."""

        def __init__(self, rec: SessionRecord, *, is_active: bool = False) -> None:
            super().__init__()
            self.session_id = rec.id
            self.session_title = rec.title
            self.is_active = is_active
            self.updated_at = rec.updated_at[11:16] if len(rec.updated_at) >= 16 else ""
            self.msg_count = sum(1 for m in rec.messages if m.get("role") == "user")
            self.cost_usd = rec.total_cost_usd
            if is_active:
                self.add_class("active-session")

        def compose(self) -> ComposeResult:
            # Text, а не разметка: заголовок из запроса может содержать [скобки]
            title_line = Text(no_wrap=True, overflow="ellipsis")
            if self.is_active:
                title_line.append("▸ ", style="bold cyan")
                title_line.append(self.session_title or "Новая сессия", style="bold")
            else:
                title_line.append("  ", style="dim")
                title_line.append(self.session_title or "Новая сессия")

            meta_parts: List[str] = []
            if self.updated_at:
                meta_parts.append(self.updated_at)
            if self.msg_count:
                meta_parts.append(f"{self.msg_count} сообщ.")
            if self.cost_usd > 0:
                meta_parts.append(f"${self.cost_usd:.3f}")
            meta = " · ".join(meta_parts) if meta_parts else "пустая"

            title_line.append(f"\n  {meta}", style="dim")
            yield Label(title_line)

    class HistoryInput(Input):
        """Поле ввода с историей команд по стрелкам вверх/вниз и сохранением черновика."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._history: List[str] = []
            self._hist_idx: int = -1
            self._draft: str = ""

        def push_history(self, text: str) -> None:
            if text and (not self._history or self._history[-1] != text):
                self._history.append(text)
            self._hist_idx = -1
            self._draft = ""

        def on_key(self, event: events.Key) -> None:
            if event.key == "up" and self._history:
                if self._hist_idx == -1:
                    self._draft = self.value
                    self._hist_idx = len(self._history) - 1
                elif self._hist_idx > 0:
                    self._hist_idx -= 1
                self.value = self._history[self._hist_idx]
            elif event.key == "down" and self._history and self._hist_idx != -1:
                if self._hist_idx < len(self._history) - 1:
                    self._hist_idx += 1
                    self.value = self._history[self._hist_idx]
                else:
                    self._hist_idx = -1
                    self.value = self._draft
            else:
                return
            self.cursor_position = len(self.value)
            event.stop()

    class VazirTextualApp(App[None]):
        """Современный минималистичный TUI: сайдбар сессий слева, чат и композитор справа."""

        TITLE = "vazir"
        CSS = """
        Screen {
            layout: vertical;
            background: $background;
        }
        #workspace {
            height: 1fr;
        }

        /* --- Левый сайдбар сессий --- */
        #sidebar {
            width: 30;
            background: $panel;
            border-right: solid $surface-lighten-1;
            padding: 1 1 0 1;
        }
        #sidebar-header {
            height: 2;
            padding: 0 1;
            margin-bottom: 1;
            border-bottom: solid $surface-lighten-1;
        }
        #sidebar-title {
            width: 1fr;
            color: $text-muted;
            text-style: bold;
            padding-top: 0;
        }
        #new-session-btn {
            min-width: 3;
            width: 3;
            height: 1;
            border: none;
            background: $surface;
            color: $accent;
            padding: 0;
        }
        #new-session-btn:hover {
            background: $accent 25%;
        }
        #sessions-list {
            height: 1fr;
            background: transparent;
            scrollbar-size: 1 1;
        }
        #sessions-list > ListItem {
            height: 3;
            padding: 0 1;
            margin-bottom: 0;
            background: transparent;
            border-left: outer transparent;
        }
        #sessions-list > ListItem.active-session {
            background: $primary 15%;
            border-left: outer $accent;
        }
        #sessions-list > ListItem.-highlight {
            background: $primary 28%;
        }

        /* --- Основная область --- */
        #main-pane {
            width: 1fr;
            background: $background;
        }
        #status-bar {
            height: 3;
            background: $surface;
            border-bottom: solid $surface-lighten-1;
            padding: 1 2 0 2;
        }
        #status-left {
            width: 1fr;
            color: $text;
        }
        #status-right {
            width: auto;
            color: $text-muted;
        }

        /* --- Лента чата --- */
        #chat-log {
            height: 1fr;
            padding: 1 2;
            background: transparent;
            scrollbar-size: 1 1;
        }

        /* --- Потоковый предпросмотр --- */
        #stream-box {
            height: auto;
            max-height: 16;
            margin: 0 2 1 2;
            background: $surface;
            border: round $accent;
            padding: 0 1;
            display: none;
        }
        #stream-header {
            color: $accent;
            text-style: bold;
            padding: 0 1;
            border-bottom: solid $surface-lighten-1;
        }
        #stream-scroll {
            height: auto;
            max-height: 13;
            padding: 0 1;
            scrollbar-size: 1 1;
        }
        #stream-preview {
            height: auto;
        }

        /* --- Нижний композитор --- */
        #composer {
            height: auto;
            margin: 0 2 1 2;
            padding: 0 1;
            background: $surface;
            border: round $surface-lighten-2;
        }
        #composer:focus-within {
            border: round $accent;
        }
        #composer.busy {
            border: round $warning;
        }
        #prompt-input {
            border: none;
            background: transparent;
            padding: 0 1;
            height: 1;
            margin-top: 1;
        }
        #prompt-input:focus {
            border: none;
        }
        #controls-bar {
            height: 1;
            margin: 1 0 0 0;
            padding: 0 1;
            border-top: solid $surface-lighten-1;
        }
        #controls-bar Select {
            height: 1;
            margin-right: 1;
        }
        #mode-select {
            width: 15;
        }
        #model-select {
            width: 1fr;
            max-width: 40;
            min-width: 18;
        }
        #controls-bar SelectCurrent {
            height: 1;
            border: none;
            padding: 0 1;
            background: transparent;
            color: $text-muted;
        }
        #controls-bar Select:focus > SelectCurrent {
            border: none;
            background: $primary 25%;
            color: $text;
        }
        #prompt-mode-btn {
            width: auto;
            min-width: 12;
            height: 1;
            border: none;
            background: transparent;
            color: $text-muted;
            padding: 0 1;
        }
        #prompt-mode-btn:hover {
            background: $primary 25%;
            color: $text;
        }
        """

        BINDINGS = [
            Binding("ctrl+n", "new_session", "Новая"),
            Binding("f8", "delete_session", "Удалить"),
            Binding("ctrl+b", "toggle_sidebar", "Сессии"),
            Binding("f2", "toggle_prompt_mode", "Промпт"),
            Binding("f3", "edit_custom_prompt", "Ред. промпт"),
            Binding("f4", "show_config", "Конфиг"),
            Binding("f5", "undo", "Отменить"),
            Binding("ctrl+l", "clear_chat", "Очистить"),
            Binding("ctrl+q", "quit", "Выход"),
        ]

        def __init__(
            self,
            root: Path,
            cfg: VazirConfig,
            router: ModelRouter,
            lsp: LSPManager,
            *,
            auto_confirm: bool = False,
            slash_handler: Optional[Callable[..., bool]] = None,
        ) -> None:
            super().__init__()
            self.root = root.resolve()
            self.cfg = cfg
            self.router = router
            self.lsp = lsp
            self.auto_confirm = auto_confirm
            self.slash_handler = slash_handler
            self.sessions = SessionManager(self.root)
            self._busy = False
            self._busy_started_at = 0.0
            self._spinner_idx = 0
            self._busy_timer: Optional[Any] = None
            self._active_activity = ""
            self._stream_chunks: List[str] = []
            self._last_streamed = ""
            self._last_stream_render = 0.0

            existing = self.sessions.list_sessions()
            self.current_session = existing[0] if existing else self._create_session()

            self.loop = AgentLoop(
                self.root,
                self.cfg,
                self.router,
                lsp=self.lsp,
                on_event=self._thread_on_event,
                on_token=self._thread_on_token,
                confirm_fn=self._thread_confirm,
                auto_confirm=self.auto_confirm,
            )
            self.state = session_to_state(self.current_session, self.loop._build_system_prompt())

        def compose(self) -> ComposeResult:
            with Horizontal(id="workspace"):
                with Vertical(id="sidebar"):
                    with Horizontal(id="sidebar-header"):
                        yield Label("СЕССИИ", id="sidebar-title")
                        yield Button("+", id="new-session-btn")
                    yield ListView(id="sessions-list")
                with Vertical(id="main-pane"):
                    with Horizontal(id="status-bar"):
                        yield Static("", id="status-left")
                        yield Static("", id="status-right")
                    yield RichLog(id="chat-log", wrap=True, highlight=False, markup=False)
                    with Vertical(id="stream-box"):
                        yield Label("● Ответ модели", id="stream-header")
                        with VerticalScroll(id="stream-scroll"):
                            yield Static("", id="stream-preview")
                    with Vertical(id="composer"):
                        yield HistoryInput(
                            placeholder="Опишите задачу или введите /help (↑↓ — история)",
                            id="prompt-input",
                        )
                        with Horizontal(id="controls-bar"):
                            yield Select(
                                [(m, m) for m in MODEL_SELECTION_MODES],
                                value=self.router.selection_mode,
                                allow_blank=False,
                                id="mode-select",
                            )
                            yield Select(
                                self._model_options(),
                                value=self.router.active_model or "__auto__",
                                allow_blank=False,
                                id="model-select",
                            )
                            yield Button("Промпт: CLI", id="prompt-mode-btn")
            yield Footer()

        def _model_options(self) -> List[tuple[str, str]]:
            opts: List[tuple[str, str]] = [("Авто (каскад)", "__auto__")]
            for m in self.cfg.models:
                ready = m.provider == "ollama" or not m.api_key_env or m.resolve_api_key()
                suffix = "" if ready else " · нет ключа"
                opts.append((f"{m.name} · {m.tier}{suffix}", m.name))
            return opts

        # --- отрисовка ---

        def on_mount(self) -> None:
            self._reload_view()
            self.query_one("#prompt-input", HistoryInput).focus()

        def _log(self, text: str, style: str = "dim") -> None:
            self.query_one("#chat-log", RichLog).write(Text(text, style=style))

        def _write_user_message(self, content: str) -> None:
            log = self.query_one("#chat-log", RichLog)
            body = Text()
            lines = content.splitlines() or [""]
            for idx, line in enumerate(lines):
                if idx > 0:
                    body.append("\n")
                body.append("┃ ", style="bold cyan")
                body.append(line, style="bold")
            header = Text.assemble(("▸ Вы", "bold cyan"))
            log.write(Group(Text(""), header, body))

        def _write_assistant_message(self, content: str) -> None:
            log = self.query_one("#chat-log", RichLog)
            log.write(Group(Text(""), Text("◆ vazir", style="bold green")))
            log.write(Markdown(content))

        def _write_welcome_card(self) -> None:
            log = self.query_one("#chat-log", RichLog)
            avail = self.router.available_models()
            model = self.router.active_model or (avail[0].name if avail else "нет модели")

            grid = Table.grid(padding=(0, 2))
            grid.add_column(style="bold cyan")
            grid.add_column()
            grid.add_row("Проект", str(self.root))
            grid.add_row("Модель", f"{model} ({self.router.selection_mode})")
            grid.add_row("Команды", "/help · /map · /tree · /model · /prompt · /undo")
            grid.add_row("Клавиши", "Ctrl+N новая · Ctrl+B сессии · F2/F3 промпт · F5 отмена")

            title = Text.assemble(("vazir ", "bold cyan"), (f"v{__version__}", "dim"))
            log.write(
                Panel(
                    grid,
                    title=title,
                    title_align="left",
                    border_style="cyan",
                    box=box.ROUNDED,
                    padding=(1, 2),
                )
            )
            self._log("Опишите задачу в поле ниже, чтобы начать работу.", "dim")

        def _refresh_sessions_list(self) -> None:
            lv = self.query_one("#sessions-list", ListView)
            lv.clear()
            items = self.sessions.list_sessions()
            selected_idx = 0
            for idx, rec in enumerate(items):
                is_active = rec.id == self.current_session.id
                lv.append(SessionListItem(rec, is_active=is_active))
                if is_active:
                    selected_idx = idx
            if items:
                lv.index = selected_idx

        def _refresh_status(self) -> None:
            avail = self.router.available_models()
            model = self.router.active_model or (avail[0].name if avail else "нет модели")
            prompt = self.state.prompt_mode or self.cfg.prompts.active_prompt

            left = Text(no_wrap=True, overflow="ellipsis")
            if self._busy:
                spinner = _SPINNER_FRAMES[self._spinner_idx % len(_SPINNER_FRAMES)]
                elapsed = _format_duration(time.monotonic() - self._busy_started_at)
                left.append(f"{spinner} ", style="bold yellow")
                left.append(self.root.name, style="bold")
                activity = f" · {self._active_activity}" if self._active_activity else ""
                left.append(f"  ·  выполнение {elapsed}{activity}", style="yellow")
            else:
                left.append("● ", style="bold green")
                left.append(self.root.name, style="bold")
                left.append("  ·  готов", style="dim")

            right = Text(no_wrap=True, overflow="ellipsis")
            right.append(model, style="bold cyan")
            right.append("  ·  ", style="dim")
            right.append("CLI+свой" if prompt == "custom" else "CLI", style="magenta" if prompt == "custom" else "dim")
            right.append(
                f"  ·  ↑{_short_num(self.state.total_input_tokens)} ↓{_short_num(self.state.total_output_tokens)}",
                style="dim",
            )
            right.append(f"  ·  ${self.state.total_cost_usd:.4f}", style="green" if self.state.total_cost_usd > 0 else "dim")

            self.query_one("#status-left", Static).update(left)
            self.query_one("#status-right", Static).update(right)

            prompt_btn = self.query_one("#prompt-mode-btn", Button)
            prompt_btn.label = "Промпт: CLI+свой" if prompt == "custom" else "Промпт: CLI"

        def _render_history(self) -> None:
            log = self.query_one("#chat-log", RichLog)
            log.clear()
            for w in self.cfg.warnings:
                self._log(f"! {w}", "yellow")
            visible = [m for m in self.state.messages if m.role in ("user", "assistant") and m.content]
            if not visible:
                self._write_welcome_card()
                return
            if self.cfg.ui.show_logo:
                log.write(Text.assemble(("vazir ", "bold cyan"), (f"v{__version__}", "dim")))
            for m in visible:
                if m.role == "user":
                    self._write_user_message(m.content)
                else:
                    self._write_assistant_message(m.content)

        def _reload_view(self) -> None:
            self._refresh_sessions_list()
            self._render_history()
            self._refresh_status()

        def _sync_selects(self) -> None:
            # без prevent программная смена значения снова вызвала бы роутер
            with self.prevent(Select.Changed):
                self.query_one("#mode-select", Select).value = self.router.selection_mode
                self.query_one("#model-select", Select).value = self.router.active_model or "__auto__"

        def _persist_model_choice(self) -> None:
            self.cfg.selection_mode = self.router.selection_mode
            self.cfg.active_model = self.router.active_model
            save_models_config(self.cfg)
            self._sync_selects()
            self._refresh_status()

        def _start_busy_state(self) -> None:
            self._busy = True
            self._busy_started_at = time.monotonic()
            self._spinner_idx = 0
            self._active_activity = "думает…"
            self.query_one("#composer").add_class("busy")
            self.query_one("#prompt-input", HistoryInput).placeholder = (
                "Агент выполняет задачу… можно набрать следующий запрос"
            )
            if self._busy_timer is not None:
                self._busy_timer.stop()
            self._busy_timer = self.set_interval(0.2, self._on_busy_tick)
            self._refresh_status()

        def _stop_busy_state(self) -> None:
            self._busy = False
            self._active_activity = ""
            if self._busy_timer is not None:
                self._busy_timer.stop()
                self._busy_timer = None
            self.query_one("#composer").remove_class("busy")
            self.query_one("#prompt-input", HistoryInput).placeholder = (
                "Опишите задачу или введите /help (↑↓ — история)"
            )
            self._refresh_status()

        def _on_busy_tick(self) -> None:
            if not self._busy:
                return
            self._spinner_idx = (self._spinner_idx + 1) % len(_SPINNER_FRAMES)
            self._refresh_status()
            if self._stream_chunks:
                spinner = _SPINNER_FRAMES[self._spinner_idx % len(_SPINNER_FRAMES)]
                self.query_one("#stream-header", Label).update(f"{spinner} Генерация ответа…")

        # --- сессии ---

        def _create_session(self) -> SessionRecord:
            return self.sessions.create_session(
                selection_mode=self.router.selection_mode,
                active_model=self.router.active_model,
                prompt_mode=self.cfg.prompts.active_prompt,
            )

        def _open_session(self, rec: SessionRecord) -> None:
            self.current_session = rec
            self.state = session_to_state(rec, self.loop._build_system_prompt())
            self._reload_view()

        def _save_current_session(self) -> None:
            state_to_session(self.current_session, self.state, self.router, self.cfg)
            self.sessions.save(self.current_session)
            self._refresh_sessions_list()

        def on_list_view_selected(self, event: ListView.Selected) -> None:
            if self._busy or not isinstance(event.item, SessionListItem):
                return
            if event.item.session_id == self.current_session.id:
                return
            rec = self.sessions.load(event.item.session_id)
            if rec is None:
                return
            if rec.active_model:
                self.router.select_model(rec.active_model)
            else:
                self.router.set_selection_mode(rec.selection_mode)
            self._sync_selects()
            self._open_session(rec)
            self.query_one("#prompt-input", HistoryInput).focus()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "new-session-btn":
                self.action_new_session()
            elif event.button.id == "prompt-mode-btn":
                self.action_toggle_prompt_mode()

        def action_new_session(self) -> None:
            if self._busy:
                return
            self._save_current_session()
            self._open_session(self._create_session())
            self.query_one("#prompt-input", HistoryInput).focus()

        def action_delete_session(self) -> None:
            if self._busy:
                return

            def _done(ok: Optional[bool]) -> None:
                if not ok:
                    return
                self.sessions.delete(self.current_session.id)
                remaining = self.sessions.list_sessions()
                self._open_session(remaining[0] if remaining else self._create_session())
                self.query_one("#prompt-input", HistoryInput).focus()

            self.push_screen(
                ConfirmCommandModal(self.current_session.title or "Новая сессия", "Удалить сессию?", "Удалить"),
                _done,
            )

        def action_clear_chat(self) -> None:
            if self._busy:
                return
            self.state.messages = [LLMMessage(role="system", content=self.loop._build_system_prompt(self.state))]
            self.state.steps.clear()
            self.state.modified_files.clear()
            self.state.read_cache.clear()
            self.state.file_read_versions.clear()
            self._save_current_session()
            self._render_history()
            self._refresh_status()

        # --- действия ---

        def action_toggle_sidebar(self) -> None:
            sidebar = self.query_one("#sidebar")
            sidebar.display = not sidebar.display

        def _set_prompt_mode(self, mode: str) -> None:
            self.state.prompt_mode = mode
            self.cfg.prompts.active_prompt = mode
            save_prompts_config(self.cfg)
            self.loop.refresh_system_prompt(self.state)
            self._refresh_status()
            if mode == "custom" and not self.cfg.prompts.custom_prompt.strip():
                self._log("! Свой промпт пуст — отправляется только базовый CLI-промпт (F3, чтобы добавить).", "yellow")
            else:
                label = "базовый CLI + свой" if mode == "custom" else "только базовый CLI"
                self._log(f"Системный промпт: {label}", "cyan")

        def action_toggle_prompt_mode(self) -> None:
            if self._busy:
                return
            cur = self.state.prompt_mode or self.cfg.prompts.active_prompt
            self._set_prompt_mode("custom" if cur == "default" else "default")

        def action_edit_custom_prompt(self) -> None:
            if self._busy:
                return

            def _on_done(new_text: Optional[str]) -> None:
                if new_text is None:
                    return
                self.cfg.prompts.custom_prompt = new_text
                self._set_prompt_mode("custom")

            self.push_screen(PromptEditorModal(self.cfg.prompts.custom_prompt), _on_done)

        def action_show_config(self) -> None:
            lines = ["Файлы конфигурации:"]
            lines += [f"  {key}: {path}" for key, path in sorted(self.cfg.config_files.items())]
            if self.cfg.source_path:
                lines.append(f"  project: {self.cfg.source_path}")
            self._log("\n".join(lines), "cyan")

        def action_undo(self) -> None:
            if self._busy:
                return
            ok, msg = self.loop.undo_last_task(self.state)
            self._log(msg, "green" if ok else "yellow")
            self._save_current_session()

        def on_select_changed(self, event: Select.Changed) -> None:
            if not isinstance(event.value, str):
                return
            if event.select.id == "mode-select":
                self.router.set_selection_mode(event.value)
            elif event.select.id == "model-select":
                self.router.select_model("auto" if event.value == "__auto__" else event.value)
            self._persist_model_choice()

        # --- ввод и команды ---

        def on_input_submitted(self, event: Input.Submitted) -> None:
            if event.input.id != "prompt-input" or self._busy:
                return
            text = event.value.strip()
            if not text:
                return
            inp = self.query_one("#prompt-input", HistoryInput)
            inp.push_history(text)
            inp.value = ""

            if text.startswith("/"):
                self._handle_slash_in_tui(text)
                return

            self._write_user_message(text)
            self._stream_chunks.clear()
            self._last_streamed = ""
            self._last_stream_render = 0.0
            self._start_busy_state()
            self._run_agent_task(text)

        def _handle_slash_in_tui(self, line: str) -> None:
            cmd, _, arg = line.partition(" ")
            arg = arg.strip()
            if cmd in ("/exit", "/quit"):
                self._save_current_session()
                self.exit()
            elif cmd == "/clear":
                self.action_clear_chat()
            elif cmd == "/new":
                self.action_new_session()
            elif cmd == "/undo":
                self.action_undo()
            elif cmd == "/config":
                self.action_show_config()
            elif cmd == "/model":
                if not arg:
                    self._log("\n".join(self.router.status_lines()), "cyan")
                    return
                ok, msg = self.router.select_model(arg)
                self._persist_model_choice()
                self._log(msg, "green" if ok else "yellow")
            elif cmd == "/mode":
                ok, msg = self.router.set_selection_mode(arg or "auto")
                if ok:
                    self._persist_model_choice()
                self._log(msg, "green" if ok else "yellow")
            elif cmd == "/prompt":
                if not arg:
                    self.action_edit_custom_prompt()
                elif arg in ("default", "custom"):
                    self._set_prompt_mode(arg)
                else:
                    self.cfg.prompts.custom_prompt = arg
                    self._set_prompt_mode("custom")
            else:
                self._run_external_slash(line)

        def _run_external_slash(self, line: str) -> None:
            # /help, /map, /tree, /grep, /read, /notes, /checkpoints, /rewind, /lsp, /cost, /models
            if self.slash_handler is None:
                return
            from vazir.ui import VazirUI
            buf: List[str] = []

            class _CaptureUI(VazirUI):
                def __init__(self) -> None:
                    super().__init__(force_plain=True, enable_history=False)
                def show_info(self, text: str) -> None:
                    buf.append(text)
                def show_warning(self, text: str) -> None:
                    buf.append(f"! {text}")
                def show_error(self, text: str) -> None:
                    buf.append(f"✗ {text}")
                def show_code(self, text: str, language: str = "text", title: str = "") -> None:
                    buf.append(text)
                def show_event(self, kind: str, message: str) -> None:
                    buf.append(f"  {kind} · {message}")

            self.slash_handler(
                line, self.root, self.cfg, self.router, self.lsp, self.loop, self.state,
                _CaptureUI(), auto_confirm=self.auto_confirm,
            )
            if buf:
                self._log("\n".join(buf), "")

        # --- агент (колбэки приходят из рабочего потока) ---

        def _thread_on_token(self, chunk: str) -> None:
            self.call_from_thread(self._ui_append_token, chunk)

        def _ui_append_token(self, chunk: str) -> None:
            self._stream_chunks.append(chunk)
            self._active_activity = "генерирует ответ"
            box_widget = self.query_one("#stream-box")
            box_widget.display = True

            now = time.monotonic()
            if now - self._last_stream_render >= 0.06:
                self._last_stream_render = now
                self.query_one("#stream-preview", Static).update(Markdown("".join(self._stream_chunks)))
                self.query_one("#stream-scroll", VerticalScroll).scroll_end(animate=False)

        def _flush_stream(self) -> None:
            if self._stream_chunks:
                self._last_streamed = "".join(self._stream_chunks)
                self._write_assistant_message(self._last_streamed)
                self._stream_chunks.clear()
            self.query_one("#stream-box").display = False
            self.query_one("#stream-preview", Static).update("")

        def _thread_on_event(self, kind: str, message: str) -> None:
            self.call_from_thread(self._ui_on_event, kind, message)

        def _ui_on_event(self, kind: str, message: str) -> None:
            log = self.query_one("#chat-log", RichLog)
            if kind == "stream_end":
                self._flush_stream()
                return
            if kind == "diff" and message.strip():
                log.write(
                    Panel(
                        Syntax(message, "diff", theme="ansi_dark", word_wrap=False, background_color="default"),
                        title="Изменения (diff)",
                        title_align="left",
                        border_style="blue",
                        box=box.ROUNDED,
                        padding=(0, 1),
                    )
                )
                return
            if kind == "cmd_line":
                self._log(f"  │ {message}", "dim")
                return

            self._active_activity = kind
            low = kind.lower()
            if any(k in low for k in ("err", "fail")):
                icon, style = "✗", "red"
            elif any(k in low for k in ("warn", "skip")):
                icon, style = "!", "yellow"
            elif any(k in low for k in ("write", "edit", "patch", "save")):
                icon, style = "✎", "cyan"
            elif any(k in low for k in ("run", "cmd", "exec", "shell")):
                icon, style = "⚡", "magenta"
            elif any(k in low for k in ("read", "grep", "search", "find", "lsp", "map")):
                icon, style = "🔍", "blue"
            elif any(k in low for k in ("done", "ok", "success")):
                icon, style = "✓", "green"
            else:
                icon, style = "·", "dim"

            line = Text("  ")
            line.append(f"{icon} {kind}", style=f"bold {style}" if style != "dim" else "dim")
            if message:
                line.append(f"  {message}", style="dim")
            log.write(line)

        def _thread_confirm(self, cmd: str) -> bool:
            ev = threading.Event()
            result = {"allow": False}

            def _ask() -> None:
                def _done(ans: Optional[bool]) -> None:
                    result["allow"] = bool(ans)
                    ev.set()
                self.push_screen(ConfirmCommandModal(cmd), _done)

            self.call_from_thread(_ask)
            ev.wait()
            return result["allow"]

        @work(thread=True)
        def _run_agent_task(self, task: str) -> None:
            try:
                answer, st = self.loop.run(task, state=self.state)
                self.state = st
                self.call_from_thread(self._finish_task, answer, None)
            except RouterError as e:
                self.call_from_thread(self._finish_task, "", str(e))
            except Exception as e:
                self.call_from_thread(self._finish_task, "", f"Ошибка: {e}")

        def _finish_task(self, answer: str, err: Optional[str]) -> None:
            elapsed = _format_duration(time.monotonic() - self._busy_started_at)
            self._flush_stream()
            # ответ, уже показанный потоком, второй раз не печатаем
            if answer and answer.strip() != self._last_streamed.strip():
                self._write_assistant_message(answer)

            log = self.query_one("#chat-log", RichLog)
            if err:
                self._log(f"✗ {err}", "bold red")
            else:
                st = self.state
                summary = (
                    f"{st.last_model or 'model'} · шагов {st.last_steps} · "
                    f"↑{_short_num(st.last_input_tokens)} ↓{_short_num(st.last_output_tokens)} · "
                    f"${st.last_cost_usd:.4f} · {elapsed}"
                )
                log.write(Rule(title=summary, style="dim", align="right"))

            self._stop_busy_state()
            self._save_current_session()
            self.query_one("#prompt-input", HistoryInput).focus()