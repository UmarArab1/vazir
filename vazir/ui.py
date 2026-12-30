"""Терминальный UI для vazir на базе rich (с fallback на обычный stdout)."""

from __future__ import annotations

import atexit
import sys
import time
from pathlib import Path
from typing import Any, List, Optional

try:
    import readline
except ImportError:
    readline = None  # type: ignore[assignment]

try:
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.syntax import Syntax
    from rich.table import Table
    from rich.text import Text

    HAS_RICH = True
except ImportError:
    HAS_RICH = False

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


def _three_col_line(left: str, center: str, right: str, width: int) -> str:
    """Выравнивает 3 короткие колонки по ширине терминала."""
    w = max(40, width)
    mid_start = max(len(left) + 2, (w - len(center)) // 2)
    right_start = max(mid_start + len(center) + 2, w - len(right))
    buf = left.ljust(mid_start) + center
    if right_start > len(buf):
        buf = buf.ljust(right_start) + right
    else:
        buf += "  " + right
    return buf


def _fmt_tok(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class VazirUI:
    """Отделяет терминальный вывод и ввод пользователя от бизнес-логики."""

    def __init__(self, *, force_plain: bool = False, enable_history: bool = True) -> None:
        self.use_rich = HAS_RICH and not force_plain
        self.console = Console() if self.use_rich else None
        self._streaming = False
        self._streamed_any = False
        self._stream_buf: List[str] = []
        self._live: Optional[Any] = None
        self._last_live_update = 0.0
        self._prompt_ctx: dict[str, Any] = {}
        self._history_path = Path.home() / ".vazir_history"
        if enable_history:
            self._init_readline()

    def set_prompt_context(
        self,
        *,
        project_name: str = "",
        session_title: str = "",
        model_name: str = "",
        selection_mode: str = "auto",
        confirm_edits: bool = False,
        prompt_mode: str = "default",
        session_count: int = 0,
    ) -> None:
        self._prompt_ctx = {
            "project_name": project_name,
            "session_title": session_title,
            "model_name": model_name,
            "selection_mode": selection_mode,
            "confirm_edits": confirm_edits,
            "prompt_mode": prompt_mode,
            "session_count": session_count,
        }

    def _init_readline(self) -> None:
        if readline is None or not sys.stdin.isatty():
            return
        try:
            readline.set_history_length(500)
            if self._history_path.is_file():
                readline.read_history_file(str(self._history_path))
            atexit.register(self._save_history)
        except OSError:
            pass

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
        if self.console is not None:
            info = Text()
            info.append(f"vazir CLI v{version}\n", style="bold white")
            info.append(f"проект: {project_name}", style="dim")
            if model_name:
                info.append(f" · модель: {model_name}", style="cyan")
            info.append("\n")
            p_label = "CLI+свой" if prompt_mode == "custom" else "CLI"
            info.append(f"промпт: {p_label} · сессий: {session_count} (/sessions)", style="dim")
            if config_path:
                info.append(f"\nконфиг: {config_path}", style="dim")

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
            print("Введите задачу или /help для списка команд (/exit — выход).")

    def prompt_input(self, prompt_text: str = "vazir> ") -> str:
        if self.console is not None and prompt_text == "vazir> ":
            ctx = self._prompt_ctx
            project_name = str(ctx.get("project_name", ""))
            session_title = str(ctx.get("session_title", ""))
            model_name = str(ctx.get("model_name", ""))
            selection_mode = str(ctx.get("selection_mode", "auto"))
            confirm_edits = bool(ctx.get("confirm_edits", False))
            prompt_mode = str(ctx.get("prompt_mode", "default"))
            session_count = int(ctx.get("session_count", 0))

            w = max(50, self.console.width)
            hint_right = "? /help · --tui полный экран"
            self.console.print()
            self.console.print(Text(hint_right.rjust(w), style="dim"))
            self.console.print(Text("─" * w, style="bright_black"))

            edit_label = "confirm-edits: ON (/confirm-edits off)" if confirm_edits else "/confirm-edits to review edits"
            p_label = "CLI+свой" if prompt_mode == "custom" else "CLI"
            mid_info = f"{session_count} сессий · промпт: {p_label}"
            self.console.print(
                Text(
                    _three_col_line(edit_label, "", mid_info, w),
                    style="yellow" if confirm_edits else "dim",
                )
            )

            top_bar = "▄" * w
            bot_bar = "▀" * w
            self.console.print(Text(top_bar, style="#2e3440"))
            try:
                line = self.console.input("[bold cyan] >  [/bold cyan]").strip()
            finally:
                self.console.print(Text(bot_bar, style="#2e3440"))

            hdr = _three_col_line("workspace (/map)", "sessions (/sessions)", "/model", w)
            val = _three_col_line(
                project_name or "~",
                (session_title[:24] if session_title else "новая сессия"),
                f"{model_name or 'auto'} ({selection_mode})",
                w,
            )
            self.console.print(Text(hdr, style="dim"))
            self.console.print(Text(val, style="cyan"))
        elif self.console is not None:
            line = self.console.input(f"\n[bold cyan]{prompt_text}[/bold cyan]").strip()
        else:
            line = input(f"\n{prompt_text}").strip()
        if line:
            self._save_history()
        return line

    def confirm_command(self, cmd: str) -> bool:
        if self.console is not None:
            self.console.print()
            self.console.print(
                Panel(
                    Text(cmd, style="bold"),
                    title="⚠ Команда не входит в список доверенных",
                    title_align="left",
                    border_style="yellow",
                    box=box.ROUNDED,
                    padding=(0, 1),
                )
            )
        else:
            self.show_warning(f"Команда не входит в список доверенных: '{cmd}'")
        try:
            if self.console is not None:
                choice = self.console.input("[bold yellow]Разрешить запуск на вашем ПК? [y/N]: [/bold yellow]")
            else:
                choice = input("Разрешить запуск на вашем ПК? [y/N]: ")
        except (EOFError, KeyboardInterrupt):
            return False
        return choice.strip().lower() in ("y", "yes", "д", "да")

    def confirm_edit(self, summary: str, diff_text: str) -> str:
        """Запрашивает подтверждение правки файла: 'allow' | 'skip' | 'allow_all'."""
        self.show_info(f"\nПодтверждение правки: {summary}")
        if diff_text.strip():
            self.show_diff(diff_text)
        try:
            if self.console is not None:
                choice = self.console.input(
                    "[bold yellow]Применить? [y=да / n=пропустить / a=разрешить все]: [/bold yellow]"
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

    def start_stream(self) -> None:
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
        if not self._streaming:
            self.start_stream()
        self._streamed_any = True
        self._stream_buf.append(token)
        # Прямой вывод без ANSI-перезаписи Live гарантирует отсутствие потерь и обрезки строк на Windows.
        sys.stdout.write(token)
        sys.stdout.flush()

    def end_stream(self) -> None:
        if self._streaming:
            if self._stream_buf and not "".join(self._stream_buf).endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        self._streaming = False
        self._stream_buf.clear()

    def show_stats(self, steps: int, in_tok: int, out_tok: int, cost_usd: float, model: str = "") -> None:
        parts = []
        if model:
            parts.append(model)
        parts.extend([
            f"шагов {steps}",
            f"↑{_fmt_tok(in_tok)} ↓{_fmt_tok(out_tok)}",
            f"${cost_usd:.4f}",
        ])
        line = " · ".join(parts)
        if self.console is not None:
            self.console.print(Rule(title=line, style="dim", align="right"))
        else:
            print(f"[{line}]")

    def show_answer(self, text: str, *, already_streamed: bool = False) -> None:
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
        if self.console is not None:
            self.console.print(text, markup=False, highlight=False)
        else:
            print(text)

    def show_warning(self, text: str) -> None:
        if self.console is not None:
            msg = Text()
            msg.append("! ", style="bold yellow")
            msg.append(text, style="yellow")
            self.console.print(msg)
        else:
            print(f"! {text}")

    def show_error(self, text: str) -> None:
        if self.console is not None:
            msg = Text()
            msg.append("✗ ", style="bold red")
            msg.append(text, style="red")
            self.console.print(msg)
        else:
            print(f"✗ {text}")

    def show_diff(self, diff_text: str) -> None:
        if not diff_text.strip():
            return
        if self.console is not None:
            syntax = Syntax(
                diff_text,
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
            print(diff_text)

    def show_code(self, text: str, language: str = "text", title: str = "") -> None:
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
                        title=title,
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
        if self._streaming:
            self.end_stream()
        if kind == "diff":
            self.show_diff(message)
            return
        if kind == "cmd_line":
            if self.console is not None:
                self.console.print(Text(f"  │ {message}", style="dim"))
            else:
                print(f"  | {message}")
            return
        if self.console is not None:
            icon, style = {
                "tool_call": ("▸", "cyan"),
                "tool_result": ("✓", "green"),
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