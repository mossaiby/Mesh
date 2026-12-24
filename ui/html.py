"""Turns model Markdown and Rich console output into HTML for the web UI.

Everything here handles untrusted text (model replies, tool output), so raw HTML
is always escaped, and images become links: loading a remote image would let a
reply send data to whoever hosts it.
"""
import io
import threading
from html import escape
from typing import Callable, Tuple

from markdown_it import MarkdownIt
from pygments import highlight
from pygments.formatters import HtmlFormatter
from pygments.lexer import Lexer
from rich.ansi import AnsiDecoder
from rich.color import ColorType
from rich.console import Console
from rich.style import Style

from render.stream_renderer import split_finished_blocks
from ui.code_language import find_lexer
from ui.latex import add_math

_MAX_HIGHLIGHT = 200_000


def highlight_code(code: str, lexer: Lexer) -> str:
    html = highlight(code, lexer, HtmlFormatter(nowrap=True))
    return html if code.endswith("\n") else html.removesuffix("\n")  # Pygments adds one


def _highlight(code: str, lang: str, _attrs: str) -> str:
    lexer = find_lexer(code, lang) if len(code) <= _MAX_HIGHLIGHT else None
    if lexer is None:
        return ""  # markdown-it escapes it itself
    return highlight_code(code, lexer)


def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener noreferrer")
    return self.renderToken(tokens, idx, options, env)


def _image(self, tokens, idx, options, env):
    token = tokens[idx]
    src = escape(str(token.attrGet("src") or ""))
    return (f'<a href="{src}" target="_blank" rel="noopener noreferrer">'
            f'[image: {escape(token.content or src, quote=False)}]</a>')


_markdown = MarkdownIt("commonmark", {"html": False, "highlight": _highlight})
_markdown.enable(["table", "strikethrough"])
_markdown.add_render_rule("link_open", _link_open)
_markdown.add_render_rule("image", _image)
add_math(_markdown)


def markdown_to_html(source: str, partial: bool = False) -> str:
    """`partial` means that more text may follow (see ui/latex.py)."""
    return _markdown.render(source, {"partial": partial})


def split_markdown(source: str) -> Tuple[str, str]:
    """Splits a reply that is still arriving into (finished blocks, the rest)."""
    return split_finished_blocks(source, _markdown)


def has_link_definitions(source: str) -> bool:
    env: dict = {}
    _markdown.parse(source, env)
    return bool(env.get("references"))


def highlight_css() -> str:
    light = HtmlFormatter(style="default").get_style_defs([".md code", ".code"])
    dark = HtmlFormatter(style="github-dark").get_style_defs([".md code", ".code"])
    return f"{light}\n@media (prefers-color-scheme: dark) {{\n{dark}\n}}\n"


def _css_color(color) -> str:
    if color is None or color.type == ColorType.DEFAULT:
        return ""
    if color.type == ColorType.STANDARD and color.number is not None:
        return f"var(--ansi{color.number})"  # follows the page's light or dark theme
    return color.get_truecolor().hex


def _style_css(style: Style) -> str:
    fg, bg = _css_color(style.color), _css_color(style.bgcolor)
    if style.reverse:
        fg, bg = bg or "var(--bg)", fg or "var(--fg)"
    rules = []
    if fg:
        rules.append(f"color:{fg}")
    if bg:
        rules.append(f"background:{bg}")
    if style.bold:
        rules.append("font-weight:600")
    if style.dim:
        rules.append("opacity:.65")
    if style.italic:
        rules.append("font-style:italic")
    if style.underline:
        rules.append("text-decoration:underline")
    if style.strike:
        rules.append("text-decoration:line-through")
    return ";".join(rules)


_plain_console = Console(file=io.StringIO(), width=10_000)


def ansi_to_html(text: str) -> str:
    lines = []
    for line in AnsiDecoder().decode(text):
        parts = []
        for segment in line.render(_plain_console):
            piece = escape(segment.text, quote=False)
            if segment.style:
                css = _style_css(segment.style)
                if css:
                    piece = f'<span style="{css}">{piece}</span>'
                link = segment.style.link
                if link and link.startswith(("http://", "https://")):
                    piece = f'<a href="{escape(link)}" target="_blank" rel="noopener noreferrer">{piece}</a>'
            parts.append(piece)
        lines.append("".join(parts))
    return "\n".join(lines)


class ConsoleStream(io.TextIOBase):
    """File object for the shared Rich console: passes on complete lines as HTML."""

    encoding = "utf-8"

    def __init__(self, emit: Callable[[str], None]):
        self._emit = emit
        self._partial = ""
        self._lock = threading.Lock()  # background threads print too

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        with self._lock:
            complete, newline, self._partial = (self._partial + text).rpartition("\n")
            if newline:
                self._emit(ansi_to_html(complete))
        return len(text)
