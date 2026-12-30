"""Терминальный UI для vazir на базе rich (с fallback на обычный stdout)."""

from __future__ import annotations

import atexit
import sys
from pathlib import Path
from typing import Any, List, Optional

try:
    import readline
except ImportError:
    readline = None  # type: ignore[assignment]

try:
    from rich.console import Console
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.syntax import Syntax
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


def _fmt_tok(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class VazirUI:
    """Отделяет терминальный вывод и ввод пользователя от бизнес-логики."""

    def __init__(self, *, force_plain: bool = False, enable_history: bool = True) -> None:
        self.use_rich = HAS_RICH and not force_plain
        self.console = Console() if self.use_rich else None
        self._streaming = False
        self._stream_buf: List[str] = []
        self._live: Optional[Any] = None
        self._history_path = Path.home() / ".vazir_history"
        if enable_history:
            self._init_readline()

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

    def show_banner(self, version: str, project_name: str, config_path: Optional[str] = None) -> None:
        subtitle = f"v{version} | проект: {project_name}"
        if config_path:
            subtitle += f" | конфиг: {config_path}"
        if self.console is not None:
            body = Text.assemble((f"{VAZIR_LOGO}\n\n", "bold cyan"), (subtitle, "white"))
            self.console.print(Panel.fit(body, border_style="cyan"))
            self.console.print(Text("Введите задачу или /help для списка команд (/exit — выход).", style="bright_black"))
        else:
            print(VAZIR_LOGO)
            print(f"vazir {subtitle}")
            print("Введите задачу или /help для списка команд (/exit — выход).")

    def prompt_input(self, prompt_text: str = "vazir> ") -> str:
        if self.console is not None:
            line = self.console.input(f"\n[bold green]{prompt_text}[/bold green]").strip()
        else:
            line = input(f"\n{prompt_text}").strip()
        if line:
            self._save_history()
        return line

    def confirm_command(self, cmd: str) -> bool:
        self.show_warning(f"Команда не входит в список доверенных: '{cmd}'")
        try:
            if self.console is not None:
                choice = self.console.input("[yellow]Разрешить запуск на вашем ПК? [y/N]: [/yellow]")
            else:
                choice = input("Разрешить запуск на вашем ПК? [y/N]: ")
        except (EOFError, KeyboardInterrupt):
            return False
        return choice.strip().lower() in ('y', 'yes', 'д', 'да')

    def start_stream(self) -> None:
        self._streaming = True
        self._stream_buf.clear()
        if self.console is not None and self.console.is_terminal:
            self.console.print()
            self._live = Live(
                Markdown(""),
                console=self.console,
                refresh_per_second=12,
                vertical_overflow="visible",
            )
            self._live.start()
        else:
            sys.stdout.write("\n")
            sys.stdout.flush()

    def stream_token(self, token: str) -> None:
        if not token:
            return
        if not self._streaming:
            self.start_stream()
        self._stream_buf.append(token)
        if self._live is not None:
            self._live.update(Markdown("".join(self._stream_buf)))
        else:
            sys.stdout.write(token)
            sys.stdout.flush()

    def end_stream(self) -> None:
        if self._live is not None:
            try:
                self._live.update(Markdown("".join(self._stream_buf)), refresh=True)
            finally:
                self._live.stop()
                self._live = None
        elif self._streaming:
            sys.stdout.write("\n")
            sys.stdout.flush()
        self._streaming = False
        self._stream_buf.clear()

    def show_stats(self, steps: int, in_tok: int, out_tok: int, cost_usd: float, model: str = "") -> None:
        parts = [
            f"{steps} steps",
            f"{_fmt_tok(in_tok)} in / {_fmt_tok(out_tok)} out",
            f"${cost_usd:.4f}",
        ]
        if model:
            parts.append(model)
        line = f"[{' | '.join(parts)}]"
        if self.console is not None:
            self.console.print(Text(line, style="dim"))
        else:
            print(line)

    def show_answer(self, text: str, *, already_streamed: bool = False) -> None:
        if already_streamed:
            self.end_stream()
            return
        if not text:
            return
        if self.console is not None:
            self.console.print()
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
            self.console.print(Text(f"⚠️ {text}", style="yellow"))
        else:
            print(f"⚠️ {text}")

    def show_error(self, text: str) -> None:
        if self.console is not None:
            self.console.print(Text(f"❌ {text}", style="bold red"))
        else:
            print(f"❌ {text}")

    def show_diff(self, diff_text: str) -> None:
        if not diff_text.strip():
            return
        if self.console is not None:
            self.console.print(Syntax(diff_text, "diff", theme="monokai", word_wrap=False))
        else:
            print(diff_text)

    def show_code(self, text: str, language: str = "text", title: str = "") -> None:
        if self.console is not None:
            syntax = Syntax(text, language, theme="monokai", word_wrap=False)
            if title:
                self.console.print(Panel(syntax, title=title, border_style="blue"))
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
            style = {
                "tool_call": "cyan",
                "tool_result": "green",
                "verify": "magenta",
                "budget": "yellow",
                "limit": "yellow",
            }.get(kind, "dim")
            self.console.print(Text(f"  [{kind}] {message}", style=style))
        else:
            print(f"  [{kind}] {message}")
