"""The terminal front end: arrow-key menus, line input and streamed Markdown."""
import asyncio
import sys
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Tuple

from rich.live import Live
from rich.markup import escape
from rich.text import Text

from glyphs import (
    ANGLE_RIGHT, ARROW_DOWN, ARROW_UP, LIGHTNING, QUESTION, RADIO_OFF, RADIO_ON, TRIANGLE_DOWN,
    TRIANGLE_UP, WRENCH,
)
from render.stream_renderer import StreamRenderer
from theme import console
from ui import UI

MAX_VISIBLE_ITEMS = 15
CUSTOM_ANSWER = "[ Type Custom Answer ]"


def read_key() -> str:
    """Reads a single keypress or arrow key event cross-platform without requiring Enter."""
    if sys.platform == "win32":
        import msvcrt
        ch = msvcrt.getch()
        if ch in (b'\x00', b'\xe0'):
            ch2 = msvcrt.getch()
            if ch2 == b'H':
                return "up"
            elif ch2 == b'P':
                return "down"
        elif ch in (b'\r', b'\n'):
            return "enter"
        elif ch == b'\x1b':
            return "escape"
        elif ch == b'\x03':
            raise KeyboardInterrupt()
        return ch.decode('utf-8', errors='ignore')
    else:
        import select
        import tty
        import termios
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            if ch == '\x1b':
                # Non-blocking check for escape sequence bytes to avoid blocking on bare Escape
                r, _, _ = select.select([sys.stdin], [], [], 0.05)
                if r:
                    ch2 = sys.stdin.read(1)
                    if ch2 == '[':
                        ch3 = sys.stdin.read(1)
                        if ch3 == 'A':
                            return "up"
                        elif ch3 == 'B':
                            return "down"
                return "escape"
            elif ch in ('\r', '\n'):
                return "enter"
            elif ch == '\x03':
                raise KeyboardInterrupt()
            return ch
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _read_line(label: str) -> Optional[str]:
    try:
        return input(f"{label} > ").strip()
    except (KeyboardInterrupt, EOFError):
        return None


def _render_menu(items: List[str], selected: int, title: str) -> Text:
    lines = [f"\n[success]{escape(title)}:[/success]"] if title else []
    lines.append(f"[dim]Use {ARROW_UP}/{ARROW_DOWN} Arrow Keys to navigate, Enter to select:[/dim]\n")

    first = max(0, min(selected - MAX_VISIBLE_ITEMS // 2, len(items) - MAX_VISIBLE_ITEMS))
    last = min(first + MAX_VISIBLE_ITEMS, len(items))
    if first > 0:
        lines.append(f"  [dim]{TRIANGLE_UP} ... ({first} items above)[/dim]")
    for idx in range(first, last):
        item = escape(items[idx])
        if idx == selected:
            lines.append(f"  [accent]{ANGLE_RIGHT} {RADIO_ON} {item}[/accent]")
        else:
            lines.append(f"    [dim]{RADIO_OFF} {item}[/dim]")
    if last < len(items):
        lines.append(f"  [dim]{TRIANGLE_DOWN} ... ({len(items) - last} items below)[/dim]")
    return Text.from_markup("\n".join(lines))


def _choose(items: List[str], title: str = "", initial: int = 0) -> Optional[str]:
    """Blocking menu. Returns the chosen item, or None on Escape or Ctrl-C.
    Without a terminal it reads a number or free text from stdin instead."""
    if not sys.stdin.isatty():
        console.print(f"[accent]{escape(title or 'Options')}:[/accent]")
        for idx, item in enumerate(items, 1):
            console.print(f"  {idx}. {escape(item)}")
        raw = _read_line("Choice")
        if raw and raw.isdigit() and 1 <= int(raw) <= len(items):
            return items[int(raw) - 1]
        return raw or None

    current = initial if 0 <= initial < len(items) else 0
    try:
        with Live(_render_menu(items, current, title), console=console,
                  auto_refresh=False, vertical_overflow="visible") as live:
            while True:
                live.update(_render_menu(items, current, title), refresh=True)
                key = read_key()
                if key == "up":
                    current = (current - 1) % len(items)
                elif key == "down":
                    current = (current + 1) % len(items)
                elif key == "enter":
                    return items[current]
                elif key == "escape":
                    return None
    except (KeyboardInterrupt, Exception):
        return None


async def _in_thread(fn: Callable, *args: Any) -> Any:
    """Keeps the event loop running while a blocking read waits for the user."""
    return await asyncio.get_running_loop().run_in_executor(None, fn, *args)


class TerminalUI(UI):
    @property
    def interactive(self) -> bool:
        return sys.stdin.isatty()

    async def read_prompt(self, engine: Any) -> str:
        return await engine.prompt_session.get_input_async()

    async def ask(self, question: str, options: Optional[List[str]] = None,
                  allow_custom: bool = True) -> Optional[str]:
        console.print(f"\n[label]{QUESTION} AI Decision Prompt:[/label] {escape(question)}")
        if not options:
            return await _in_thread(_read_line, "Your Answer")

        choices = list(options) + ([CUSTOM_ANSWER] if allow_custom else [])
        answer = await _in_thread(_choose, choices)
        if answer is None:
            console.print("[warning]Cancelled.[/warning]")
        elif allow_custom and answer == CUSTOM_ANSWER:
            console.print("[label]Custom Choice Selected:[/label]")
            return await _in_thread(_read_line, "Custom Answer")
        else:
            console.print(f"[success]Selected:[/success] {escape(answer)}")
        return answer

    async def pick(self, title: str, items: List[str], initial: int = 0) -> Optional[str]:
        if not items:
            return None
        return await _in_thread(_choose, items, title, initial)

    async def ask_text(self, label: str) -> Optional[str]:
        return await _in_thread(_read_line, label)

    async def confirm(self, question: str, yes: str, no: str) -> bool:
        def button(label: str) -> str:
            return f"[label]{escape(f'[{label[0].upper()}]')}[/label]{escape(label[1:])}"

        console.print(
            f"[accent]{escape(question)}[/accent] {button(yes)} / {button(no)} "
            f"[dim](Enter = {escape(yes.lower())}, Esc = {escape(no.lower())})[/dim]"
        )

        def wait() -> bool:
            while True:
                try:
                    key = (read_key() or "").lower()
                except (KeyboardInterrupt, Exception):
                    return False
                if key in (yes[0].lower(), "y", "enter"):
                    return True
                if key in (no[0].lower(), "n", "q", "escape"):
                    return False

        return await _in_thread(wait)

    async def render_stream(self, chunks: AsyncGenerator[Dict[str, Any], None],
                            debug_mode: bool = False) -> Tuple[str, str]:
        return await StreamRenderer().render_stream(chunks, debug_mode=debug_mode)

    def tool_call(self, name: str, args: str, debug_mode: bool = False) -> None:
        title = f"[brand]{WRENCH} DEBUG - Tool Request:[/brand]" if debug_mode \
            else f"[accent]{LIGHTNING} Tool Request:[/accent]"
        console.print(f"{title} [tool]{escape(name)}[/tool]([dim]{escape(args)}[/dim])")

    def tool_result(self, handle: Any, name: str, result: Any, debug_mode: bool = False) -> None:
        if debug_mode:
            console.print(f"[brand]{WRENCH} DEBUG - Tool Result ([tool]{escape(name)}[/tool]):[/brand]")
            console.print(result, markup=False)

    def clear(self) -> None:
        console.clear()
