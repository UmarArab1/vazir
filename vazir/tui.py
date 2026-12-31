"""Интерактивный полноэкранный TUI для vazir на базе textual (мышь, стрелки, Tab, сессии слева)."""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from vazir import __version__
from vazir.agent.loop import AgentLoop, AgentState
from vazir.agent.router import LLMMessage, ModelRouter, RouterError, ToolCall
from vazir.context.mapper import collect_files, fmt_tokens
from vazir.tools.runner import ExecutionRunner
from vazir.core.config import (
    MODEL_SELECTION_MODES,
    THINKING_LEVELS,
    VazirConfig,
    discover_ollama_models,
    merge_ollama_models,
    save_models_config,
    save_prompts_config,
)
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
        OptionList,
        RichLog,
        Select,
        Static,
        TextArea,
    )
    from textual.widgets.option_list import Option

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


def extract_user_prompt_text(raw: str) -> str:
    """Извлекает исходный запрос пользователя без служебных блоков автоконтекста и @файлов."""
    text = raw.split("\n\n[ATTACHED FILE:", 1)[0]
    if "[USER TASK]\n" in text:
        text = text.split("[USER TASK]\n", 1)[1]
    elif text.startswith("[AUTO CONTEXT MAP"):
        lines_after = text.splitlines()
        idx = 1
        while idx < len(lines_after):
            ln = lines_after[idx].strip()
            if (
                not ln
                or ln.startswith(("PROJECT CODE MAP:", "├──", "└──", "│", "..."))
                or ln.endswith("/")
            ):
                idx += 1
                continue
            break
        text = "\n".join(lines_after[idx:])
    return text.strip()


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
        title_src = extract_user_prompt_text(first_user)
        first_line = next((ln.strip() for ln in title_src.splitlines() if ln.strip()), "")
        clean = first_line or title_src
        rec.title = (clean[:32] + "...") if len(clean) > 32 else clean
    rec.messages = serialized
    rec.modified_files = list(state.modified_files)
    rec.undo_stack = list(state.undo_stack)
    rec.undo_files = dict(state.undo_files)
    rec.total_cost_usd = state.total_cost_usd
    rec.total_input_tokens = state.total_input_tokens
    rec.total_output_tokens = state.total_output_tokens
    rec.total_steps = state.total_steps or len(state.steps)
    rec.selection_mode = router.selection_mode
    rec.active_model = router.active_model
    rec.prompt_mode = state.prompt_mode or cfg.prompts.active_prompt
    rec.thinking_level = state.thinking_level or router.thinking_level
    rec.plan_mode = state.plan_mode
    rec.plan_items = list(state.plan_items)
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
        thinking_level=rec.thinking_level or "auto",
        plan_mode=bool(rec.plan_mode),
        plan_items=list(rec.plan_items),
        total_cost_usd=rec.total_cost_usd,
        total_input_tokens=rec.total_input_tokens,
        total_output_tokens=rec.total_output_tokens,
        total_steps=rec.total_steps,
    )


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

    class AskUserModal(ModalScreen[str]):
        """Модальное окно для уточняющего вопроса от агента (ask_user)."""

        CSS = """
        AskUserModal {
            align: center middle;
            background: $background 75%;
        }
        #ask-box {
            width: 74;
            max-width: 92%;
            height: auto;
            border: round $accent;
            background: $surface;
            padding: 1 2;
        }
        #ask-title {
            text-style: bold;
            color: $accent;
        }
        #ask-question {
            margin-top: 1;
            color: $text;
        }
        #ask-options {
            margin-top: 1;
            height: auto;
        }
        #ask-options Button {
            margin-bottom: 0;
            width: 100%;
        }
        #ask-input {
            margin-top: 1;
        }
        """
        BINDINGS = [Binding("escape", "cancel", "Отмена")]

        def __init__(self, question: str, options: List[str]) -> None:
            super().__init__()
            self.question = question
            self.options = options

        def compose(self) -> ComposeResult:
            with Vertical(id="ask-box"):
                yield Label("?  Вопрос от агента", id="ask-title")
                yield Static(Text(self.question), id="ask-question")
                if self.options:
                    with Vertical(id="ask-options"):
                        for idx, opt in enumerate(self.options):
                            yield Button(f"{idx + 1}. {opt}", id=f"opt-{idx}")
                yield Input(placeholder="Или введите свой ответ и нажмите Enter", id="ask-input")

        def on_mount(self) -> None:
            self.query_one("#ask-input", Input).focus()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            bid = event.button.id or ""
            if bid.startswith("opt-"):
                idx = int(bid.split("-", 1)[1])
                if 0 <= idx < len(self.options):
                    self.dismiss(self.options[idx])

        def on_input_submitted(self, event: Input.Submitted) -> None:
            self.dismiss(event.value.strip())

        def action_cancel(self) -> None:
            self.dismiss("")

    class ConfirmEditModal(ModalScreen[str]):
        """Модальное окно подтверждения правки файла с diff (--confirm-edits)."""

        CSS = """
        ConfirmEditModal {
            align: center middle;
            background: $background 75%;
        }
        #edit-box {
            width: 88;
            max-width: 95%;
            height: 28;
            border: round $accent;
            background: $surface;
            padding: 1 2;
        }
        #edit-title {
            text-style: bold;
            color: $accent;
        }
        #edit-diff-wrap {
            height: 1fr;
            margin-top: 1;
            padding: 0 1;
            background: $background;
            border: solid $surface-lighten-2;
        }
        #edit-btns {
            margin-top: 1;
            height: auto;
            align: right middle;
        }
        #edit-hint {
            width: 1fr;
            color: $text-muted;
            padding-top: 1;
        }
        #edit-btns Button {
            margin-left: 1;
        }
        """
        BINDINGS = [
            Binding("escape", "skip", "Пропустить"),
            Binding("n", "skip", "Пропустить"),
            Binding("y", "allow", "Применить"),
            Binding("a", "allow_all", "Все"),
        ]

        def __init__(self, summary: str, diff_text: str) -> None:
            super().__init__()
            self.summary = summary
            self.diff_text = diff_text

        def compose(self) -> ComposeResult:
            with Vertical(id="edit-box"):
                yield Label(f"✎  Подтверждение правки: {self.summary}", id="edit-title")
                with VerticalScroll(id="edit-diff-wrap"):
                    if self.diff_text.strip():
                        yield Static(Syntax(self.diff_text, "diff", theme="ansi_dark", word_wrap=False, background_color="default"))
                    else:
                        yield Static(Text(self.summary))
                with Horizontal(id="edit-btns"):
                    yield Label("Y — применить · N/Esc — пропустить · A — все в задаче", id="edit-hint")
                    yield Button("Пропустить", id="skip")
                    yield Button("Разрешить все", variant="warning", id="allow_all")
                    yield Button("Применить", variant="success", id="allow")

        def on_mount(self) -> None:
            self.query_one("#allow", Button).focus()

        def action_skip(self) -> None:
            self.dismiss("skip")

        def action_allow(self) -> None:
            self.dismiss("allow")

        def action_allow_all(self) -> None:
            self.dismiss("allow_all")

        def on_button_pressed(self, event: Button.Pressed) -> None:
            self.dismiss(event.button.id or "skip")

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
        """Поле ввода с историей команд (↑/↓) и поддержкой @file-подсказок."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._history: List[str] = []
            self._hist_idx: int = -1
            self._draft: str = ""
            self.mention_active: bool = False
            self.on_mention_nav: Optional[Callable[[str], bool]] = None

        def push_history(self, text: str) -> None:
            if text and (not self._history or self._history[-1] != text):
                self._history.append(text)
            self._hist_idx = -1
            self._draft = ""

        def on_key(self, event: events.Key) -> None:
            if self.mention_active and self.on_mention_nav is not None and event.key in ("up", "down", "tab", "escape"):
                if self.on_mention_nav(event.key):
                    event.stop()
                    event.prevent_default()
                    return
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

        /* --- Нижний композитор (минималистичный Gemini CLI стиль) --- */
        #composer {
            height: auto;
            margin: 0 2 0 2;
            padding: 0 0;
            background: transparent;
            border-top: heavy $surface-lighten-2;
            border-bottom: heavy $surface-lighten-2;
        }
        #composer:focus-within {
            border-top: heavy $accent;
            border-bottom: heavy $accent;
        }
        #composer.busy {
            border-top: heavy $warning;
            border-bottom: heavy $warning;
        }
        #prompt-input {
            border: none;
            background: $surface;
            padding: 0 1;
            height: 1;
            margin: 0;
        }
        #prompt-input:focus {
            border: none;
        }
        #controls-bar {
            height: auto;
            min-height: 1;
            margin: 0 2 1 2;
            padding: 0 0;
            background: transparent;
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
            max-width: 44;
            min-width: 22;
        }
        #controls-bar SelectCurrent {
            height: 1;
            border: none;
            padding: 0 1;
            background: $panel;
            color: $text;
        }
        #controls-bar Select:focus > SelectCurrent {
            border: none;
            background: $primary 30%;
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
        #stop-btn {
            width: auto;
            min-width: 10;
            height: 1;
            border: none;
            background: $error 30%;
            color: $error;
            padding: 0 1;
            margin-left: 1;
            display: none;
        }
        #stop-btn:hover {
            background: $error 50%;
        }
        #mention-list {
            height: auto;
            max-height: 8;
            margin: 0 2 0 2;
            background: $surface;
            border: round $accent;
            display: none;
        }
        """

        BINDINGS = [
            Binding("escape", "cancel_task", "Стоп"),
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
            confirm_edits: Optional[bool] = None,
            plan_mode: bool = False,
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
            self._cancel_event = threading.Event()
            self._project_files: List[str] = []
            self._mention_span: Optional[tuple[int, int]] = None
            self._stream_chunks: List[str] = []
            self._thinking_chunks: List[str] = []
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
                on_thinking=self._thread_on_thinking,
                confirm_fn=self._thread_confirm,
                edit_confirm_fn=self._thread_confirm_edit,
                ask_fn=self._thread_ask_user,
                auto_confirm=self.auto_confirm,
                confirm_edits=confirm_edits,
                plan_mode=plan_mode,
                close_lsp_on_finish=False,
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
                    yield OptionList(id="mention-list")
                    with Vertical(id="composer"):
                        yield HistoryInput(
                            placeholder="Опишите задачу, @файл для прикрепления или /help (↑↓ — история)",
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
                                value=self._current_model_select_value(),
                                allow_blank=False,
                                id="model-select",
                            )
                            yield Button("Промпт: CLI", id="prompt-mode-btn")
                            yield Button("Стоп (Esc)", id="stop-btn")
            yield Footer()

        def _model_options(self) -> List[tuple[str, str]]:
            opts: List[tuple[str, str]] = [("Авто (каскад всех)", "__auto__")]
            providers = list(dict.fromkeys(m.provider for m in self.cfg.models if m.enabled))
            for prov in providers:
                opts.append((f"Провайдер: {prov}", f"provider:{prov}"))
            for m in self.cfg.models:
                if not m.enabled:
                    continue
                ready = m.provider == "ollama" or not m.api_key_env or m.resolve_api_key()
                suffix = "" if ready else " · нет ключа"
                opts.append((f"{m.name} · {m.tier}{suffix}", m.name))
            return opts

        def _current_model_select_value(self) -> str:
            if self.router.active_model:
                return self.router.active_model
            if self.router.active_provider:
                return f"provider:{self.router.active_provider}"
            return "__auto__"

        # --- отрисовка ---

        def on_mount(self) -> None:
            inp = self.query_one("#prompt-input", HistoryInput)
            inp.on_mention_nav = self._handle_mention_key
            self._reload_view()
            inp.focus()
            self._discover_ollama_async()

        def on_unmount(self) -> None:
            self.lsp.close_all()
            self.loop.mcp.close_all()

        @work(thread=True)
        def _discover_ollama_async(self) -> None:
            ollama_cfg = next((m for m in self.cfg.models if m.provider == "ollama"), None)
            url = ollama_cfg.base_url if ollama_cfg else None
            tags = discover_ollama_models(url, timeout=0.8)
            if tags and self.is_running:
                self.call_from_thread(self._apply_discovered_ollama, tags, url)

        def _apply_discovered_ollama(self, tags: List[str], url: Optional[str]) -> None:
            if merge_ollama_models(self.cfg, tags, base_url=url):
                self.router.models = list(self.cfg.models)
                self._refresh_model_select()

        def _refresh_model_select(self) -> None:
            sel = self.query_one("#model-select", Select)
            with self.prevent(Select.Changed):
                sel.set_options(self._model_options())
                sel.value = self._current_model_select_value()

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
            self.run_worker(self._rebuild_sessions_list(), exclusive=True)

        async def _rebuild_sessions_list(self) -> None:
            if not self.is_running:
                return
            lv = self.query_one("#sessions-list", ListView)
            await lv.clear()
            items = self.sessions.list_sessions()
            selected_idx = 0
            new_nodes: List[SessionListItem] = []
            for idx, rec in enumerate(items):
                is_active = rec.id == self.current_session.id
                new_nodes.append(SessionListItem(rec, is_active=is_active))
                if is_active:
                    selected_idx = idx
            if new_nodes:
                await lv.extend(new_nodes)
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
            if self.loop.plan_mode or self.state.plan_mode:
                right.append("[PLAN]  ", style="bold yellow")
            right.append(model, style="bold cyan")
            if self.router.thinking_level != "auto":
                right.append(f"  ·  think:{self.router.thinking_level}", style="magenta")
            right.append("  ·  ", style="dim")
            right.append("CLI+свой" if prompt == "custom" else "CLI", style="magenta" if prompt == "custom" else "dim")
            right.append(
                f"  ·  ↑{fmt_tokens(self.state.total_input_tokens)} ↓{fmt_tokens(self.state.total_output_tokens)}",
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
                    self._write_user_message(extract_user_prompt_text(m.content) or m.content)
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
                self.query_one("#model-select", Select).value = self._current_model_select_value()

        def _persist_model_choice(self) -> None:
            self.cfg.selection_mode = self.router.selection_mode
            self.cfg.active_model = self.router.active_model
            save_models_config(self.cfg)
            self._sync_selects()
            self._refresh_status()

        def _start_busy_state(self) -> None:
            self._busy = True
            self._cancel_event.clear()
            self._busy_started_at = time.monotonic()
            self._spinner_idx = 0
            self._active_activity = "думает…"
            self.query_one("#composer").add_class("busy")
            self.query_one("#stop-btn").display = True
            self.query_one("#prompt-input", HistoryInput).placeholder = (
                "Агент выполняет задачу… Esc или «Стоп» для отмены"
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
            self.query_one("#stop-btn").display = False
            self.query_one("#prompt-input", HistoryInput).placeholder = (
                "Опишите задачу, @файл для прикрепления или /help (↑↓ — история)"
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
            elif event.button.id == "stop-btn":
                self.action_cancel_task()

        def action_cancel_task(self) -> None:
            inp = self.query_one("#prompt-input", HistoryInput)
            if inp.mention_active:
                self._hide_mentions()
                return
            if self._busy:
                self._cancel_event.set()
                self._active_activity = "остановка…"
                self._refresh_status()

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
            self.state.total_steps = 0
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
            if ok:
                self.state.read_cache.clear()
                self.state.file_read_versions.clear()
            self._log(msg, "green" if ok else "yellow")
            self._save_current_session()

        def on_select_changed(self, event: Select.Changed) -> None:
            if not isinstance(event.value, str):
                return
            if event.select.id == "mode-select":
                self.router.set_selection_mode(event.value)
            elif event.select.id == "model-select":
                val = event.value
                if val == "__auto__":
                    self.router.select_model("auto")
                elif val.startswith("provider:"):
                    self.router.select_model(val.split(":", 1)[1])
                else:
                    self.router.select_model(val)
            self._persist_model_choice()

        # --- @file автодополнение ---

        def _ensure_project_files(self) -> List[str]:
            if not self._project_files:
                entries, _ = collect_files(
                    self.root,
                    all_files=True,
                    ignore_dirs=self.cfg.project.ignore_dirs,
                    ignore_files=self.cfg.project.ignore_files,
                )
                self._project_files = [e.rel for e in entries]
            return self._project_files

        def _hide_mentions(self) -> None:
            ol = self.query_one("#mention-list", OptionList)
            ol.display = False
            ol.clear_options()
            self._mention_span = None
            self.query_one("#prompt-input", HistoryInput).mention_active = False

        def _apply_mention(self, rel_path: str) -> None:
            inp = self.query_one("#prompt-input", HistoryInput)
            span = self._mention_span
            if span is not None:
                start, end = span
                val = inp.value
                replacement = f"@{rel_path} "
                inp.value = val[:start] + replacement + val[end:]
                inp.cursor_position = start + len(replacement)
            self._hide_mentions()
            inp.focus()

        def _handle_mention_key(self, key: str) -> bool:
            ol = self.query_one("#mention-list", OptionList)
            if not ol.display or ol.option_count == 0:
                return False
            if key == "escape":
                self._hide_mentions()
                return True
            if key == "down":
                cur = 0 if ol.highlighted is None else ol.highlighted
                ol.highlighted = (cur + 1) % ol.option_count
                return True
            if key == "up":
                cur = 0 if ol.highlighted is None else ol.highlighted
                ol.highlighted = (cur - 1) % ol.option_count
                return True
            if key == "tab":
                idx = 0 if ol.highlighted is None else ol.highlighted
                opt = ol.get_option_at_index(idx)
                self._apply_mention(str(opt.id or opt.prompt))
                return True
            return False

        def on_input_changed(self, event: Input.Changed) -> None:
            if event.input.id != "prompt-input" or self._busy:
                return
            inp = self.query_one("#prompt-input", HistoryInput)
            cur = inp.cursor_position
            if cur == 0 and len(event.value) > 0:
                cur = len(event.value)
            before = event.value[:cur]
            m = re.search(r'(?:^|\s)(@([^\s@]*))$', before)
            if not m:
                self._hide_mentions()
                return
            prefix = m.group(2).lower()
            files = self._ensure_project_files()
            starts = [f for f in files if f.lower().startswith(prefix)]
            contains = [f for f in files if prefix in f.lower() and not f.lower().startswith(prefix)]
            matches = (starts + contains)[:8]
            if not matches:
                self._hide_mentions()
                return
            self._mention_span = (m.start(1), cur)
            ol = self.query_one("#mention-list", OptionList)
            ol.clear_options()
            for rel in matches:
                ol.add_option(Option(rel, id=rel))
            ol.highlighted = 0
            ol.display = True
            inp.mention_active = True

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            if event.option_list.id == "mention-list":
                self._apply_mention(str(event.option.id or event.option.prompt))

        # --- ввод и команды ---

        def on_input_submitted(self, event: Input.Submitted) -> None:
            if event.input.id != "prompt-input" or self._busy:
                return
            self._hide_mentions()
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
            self._thinking_chunks.clear()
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
            elif cmd == "/plan":
                if not arg:
                    cur = bool(self.loop.plan_mode or self.state.plan_mode)
                    self._log(f"Режим /plan (read-only): {'on' if cur else 'off'}", "cyan")
                elif arg.lower() in ("on", "1", "true", "да"):
                    self.loop.plan_mode = True
                    self.state.plan_mode = True
                    self.loop.refresh_system_prompt(self.state)
                    self._refresh_status()
                    self._log("Режим /plan включён (read-only).", "yellow")
                elif arg.lower() in ("off", "0", "false", "нет"):
                    self.loop.plan_mode = False
                    self.state.plan_mode = False
                    self.loop.refresh_system_prompt(self.state)
                    self._refresh_status()
                    self._log("Режим /plan выключен.", "green")
                else:
                    self._log("! Использование: /plan [on|off]", "yellow")
            elif cmd == "/think":
                if not arg:
                    self._log(
                        f"Глубина рассуждений: {self.router.thinking_level} ({', '.join(THINKING_LEVELS)})",
                        "cyan",
                    )
                else:
                    ok, msg = self.router.set_thinking_level(arg)
                    if ok:
                        self.cfg.thinking_level = self.router.thinking_level
                        self.state.thinking_level = self.router.thinking_level
                        save_models_config(self.cfg)
                        self._refresh_status()
                    self._log(msg, "green" if ok else "yellow")
            elif cmd == "/compact":
                self._start_busy_state()
                self._active_activity = "сжатие контекста…"
                self._run_compact_async()
            elif cmd == "/prompt":
                if not arg:
                    self.action_edit_custom_prompt()
                elif arg in ("default", "custom"):
                    self._set_prompt_mode(arg)
                else:
                    self.cfg.prompts.custom_prompt = arg
                    self._set_prompt_mode("custom")
            elif cmd == "/exec":
                if not arg:
                    self._log("! Использование: /exec <cmd>", "yellow")
                    return
                self._log(f"$ {arg}", "cyan")
                self._start_busy_state()
                self._active_activity = "выполнение команды"
                self._run_exec_async(arg)
            else:
                c_name = cmd.lstrip("/").strip()
                custom_spec = self.loop.extensions.commands.get(c_name)
                if custom_spec is not None:
                    expanded = custom_spec.render(arg)
                    self._write_user_message(line)
                    self._stream_chunks.clear()
                    self._thinking_chunks.clear()
                    self._last_streamed = ""
                    self._last_stream_render = 0.0
                    self._start_busy_state()
                    self._run_agent_task(expanded)
                    return
                self._run_external_slash(line)

        @work(thread=True)
        def _run_exec_async(self, command: str) -> None:
            def _on_line(ln: str) -> None:
                if self.is_running:
                    self.call_from_thread(self._log, f"  │ {ln}", "dim")

            ok, out = ExecutionRunner.run_streaming(
                command,
                self.root,
                on_line=_on_line,
                timeout=self.cfg.project.command_timeout,
                extra_prefixes=self.cfg.project.safe_command_prefixes,
                auto_confirm=self.auto_confirm,
                confirm_fn=self._thread_confirm,
                cancel_event=self._cancel_event,
            )
            if self.is_running:
                self.call_from_thread(self._finish_exec, ok, out)

        def _finish_exec(self, ok: bool, out: str) -> None:
            self._stop_busy_state()
            self._log(out, "" if ok else "red")
            self.call_after_refresh(lambda: self.query_one("#prompt-input", HistoryInput).focus())

        @work(thread=True)
        def _run_compact_async(self) -> None:
            ok, msg = self.loop.compact_history(self.state)
            if self.is_running:
                self.call_from_thread(self._finish_compact, ok, msg)

        def _finish_compact(self, ok: bool, msg: str) -> None:
            self._stop_busy_state()
            self._save_current_session()
            self._log(msg, "green" if ok else "yellow")
            self.call_after_refresh(lambda: self.query_one("#prompt-input", HistoryInput).focus())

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
                def show_diff(self, diff_text: str) -> None:
                    buf.append(diff_text)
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

        def _thread_on_thinking(self, chunk: str) -> None:
            if not self.is_running:
                return
            self.call_from_thread(self._ui_append_thinking, chunk)

        def _ui_append_thinking(self, chunk: str) -> None:
            self._thinking_chunks.append(chunk)
            self._active_activity = "размышляет…"
            self.query_one("#stream-header", Label).update("💭 Мысли модели")
            self.query_one("#stream-box").display = True

            now = time.monotonic()
            if now - self._last_stream_render >= 0.06:
                self._last_stream_render = now
                self.query_one("#stream-preview", Static).update(
                    Text("".join(self._thinking_chunks), style="dim")
                )
                self.query_one("#stream-scroll", VerticalScroll).scroll_end(animate=False)

        def _flush_thinking(self) -> None:
            if self._thinking_chunks:
                thought_text = "".join(self._thinking_chunks).strip()
                self._thinking_chunks.clear()
                if thought_text:
                    self.query_one("#chat-log", RichLog).write(
                        Panel(
                            Text(thought_text, style="dim"),
                            title="💭 Мысли модели",
                            title_align="left",
                            border_style="bright_black",
                            box=box.ROUNDED,
                            padding=(0, 1),
                        )
                    )
            if not self._stream_chunks:
                self.query_one("#stream-box").display = False
                self.query_one("#stream-preview", Static).update("")
                self.query_one("#stream-header", Label).update("● Ответ модели")

        def _thread_on_token(self, chunk: str) -> None:
            if not self.is_running:
                return
            self.call_from_thread(self._ui_append_token, chunk)

        def _ui_append_token(self, chunk: str) -> None:
            if self._thinking_chunks:
                self._flush_thinking()
            self._stream_chunks.append(chunk)
            self._active_activity = "генерирует ответ"
            self.query_one("#stream-header", Label).update("● Ответ модели")
            box_widget = self.query_one("#stream-box")
            box_widget.display = True

            now = time.monotonic()
            if now - self._last_stream_render >= 0.06:
                self._last_stream_render = now
                self.query_one("#stream-preview", Static).update(Markdown("".join(self._stream_chunks)))
                self.query_one("#stream-scroll", VerticalScroll).scroll_end(animate=False)

        def _flush_stream(self) -> None:
            self._flush_thinking()
            if self._stream_chunks:
                self._last_streamed = "".join(self._stream_chunks)
                self._write_assistant_message(self._last_streamed)
                self._stream_chunks.clear()
            self.query_one("#stream-box").display = False
            self.query_one("#stream-preview", Static).update("")
            self.query_one("#stream-header", Label).update("● Ответ модели")

        def _thread_on_event(self, kind: str, message: str) -> None:
            if not self.is_running:
                return
            self.call_from_thread(self._ui_on_event, kind, message)

        def _ui_on_event(self, kind: str, message: str) -> None:
            if kind == "thinking_start":
                self._active_activity = "думает…"
                return
            if kind == "thinking_end":
                return
            if kind == "thinking_stream_end":
                self._flush_thinking()
                return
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
            if kind == "plan" and message.strip():
                log.write(
                    Panel(
                        Text(message),
                        title="План задачи",
                        title_align="left",
                        border_style="cyan",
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
            if not self.is_running:
                return False
            ev = threading.Event()
            result = {"allow": False}

            def _ask() -> None:
                def _done(ans: Optional[bool]) -> None:
                    result["allow"] = bool(ans)
                    ev.set()
                self.push_screen(ConfirmCommandModal(cmd), _done)

            self.call_from_thread(_ask)
            while not ev.wait(0.2):
                if not self.is_running:
                    return False
            return result["allow"]

        def _thread_ask_user(self, question: str, options: List[str]) -> str:
            if not self.is_running:
                return ""
            ev = threading.Event()
            result = {"answer": ""}

            def _ask() -> None:
                def _done(ans: Optional[str]) -> None:
                    result["answer"] = ans or ""
                    ev.set()
                self.push_screen(AskUserModal(question, options), _done)

            self.call_from_thread(_ask)
            while not ev.wait(0.2):
                if not self.is_running:
                    return ""
            return result["answer"]

        def _thread_confirm_edit(self, summary: str, diff_text: str) -> str:
            if not self.is_running:
                return "skip"
            ev = threading.Event()
            result = {"choice": "skip"}

            def _ask() -> None:
                def _done(ans: Optional[str]) -> None:
                    result["choice"] = ans or "skip"
                    ev.set()
                self.push_screen(ConfirmEditModal(summary, diff_text), _done)

            self.call_from_thread(_ask)
            while not ev.wait(0.2):
                if not self.is_running:
                    return "skip"
            return result["choice"]

        @work(thread=True)
        def _run_agent_task(self, task: str) -> None:
            try:
                answer, st = self.loop.run(task, state=self.state, cancel_event=self._cancel_event)
                self.state = st
                self.call_from_thread(self._finish_task, answer, None)
            except RouterError as e:
                self.call_from_thread(self._finish_task, "", str(e))
            except Exception as e:
                self.call_from_thread(self._finish_task, "", f"Ошибка: {e}")

        def _finish_task(self, answer: str, err: Optional[str]) -> None:
            self._project_files.clear()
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
                    f"↑{fmt_tokens(st.last_input_tokens)} ↓{fmt_tokens(st.last_output_tokens)} · "
                    f"${st.last_cost_usd:.4f} · {elapsed}"
                )
                log.write(Rule(title=summary, style="dim", align="right"))

            self._stop_busy_state()
            state_to_session(self.current_session, self.state, self.router, self.cfg)
            self.sessions.save(self.current_session)
            self._refresh_sessions_list()
            self.call_after_refresh(lambda: self.query_one("#prompt-input", HistoryInput).focus())