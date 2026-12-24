"""
The boundary between Mesh and whatever the user is looking at.

Everything that waits for the user, and every streamed model reply, goes through
the active `UI`. Code outside this package never reads the keyboard itself. The
terminal is the default; another front end implements `UI` and calls `set_ui()`
before the engine starts.

One-way output (status lines, tables, listings) still goes through the shared
`theme.console`. A front end that is not a terminal captures it by assigning its
own stream to `console.file`.
"""
from abc import ABC, abstractmethod
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple


class UI(ABC):
    """
    All text passed in is plain text, not Rich markup.

    Methods that ask something return None when the user cancels. Callers must
    treat that as "no": a cancelled approval is never an approval.
    """

    @property
    @abstractmethod
    def interactive(self) -> bool:
        """Whether somebody is there to answer. False for piped or scripted input."""

    @abstractmethod
    async def read_prompt(self, engine: Any) -> str:
        """Waits for the next user message or command. Cancellable. Raises
        KeyboardInterrupt or EOFError when the user wants to leave."""

    @abstractmethod
    async def ask(self, question: str, options: Optional[List[str]] = None,
                  allow_custom: bool = True) -> Optional[str]:
        """Puts a decision to the user. Returns the chosen option, or typed text
        when there are no options or `allow_custom` is set."""

    @abstractmethod
    async def pick(self, title: str, items: List[str], initial: int = 0) -> Optional[str]:
        """Lets the user pick from a possibly long list, starting at `initial`."""

    @abstractmethod
    async def ask_text(self, label: str) -> Optional[str]:
        """Reads one line of text. An empty answer is "", not None."""

    @abstractmethod
    async def confirm(self, question: str, yes: str, no: str) -> bool:
        """Asks a two-way question whose default is `yes`. Cancelling means no."""

    @abstractmethod
    async def render_stream(self, chunks: AsyncGenerator[Dict[str, Any], None],
                            debug_mode: bool = False) -> Tuple[str, str]:
        """Shows a streamed reply. Returns (content, reasoning)."""

    @abstractmethod
    def tool_call(self, name: str, args: str, debug_mode: bool = False) -> Any:
        """Shows that the model called a tool. Returns a handle for `tool_result`."""

    @abstractmethod
    def tool_result(self, handle: Any, name: str, result: Any, debug_mode: bool = False) -> None:
        """Shows what the tool returned."""

    @abstractmethod
    def clear(self) -> None:
        """Clears the visible output."""


_active: Optional[UI] = None


def get_ui() -> UI:
    global _active
    if _active is None:
        from ui.terminal import TerminalUI
        _active = TerminalUI()
    return _active


def set_ui(ui: Optional[UI]) -> None:
    """Replaces the active UI. None goes back to the terminal."""
    global _active
    _active = ui
