"""Shows a tool's JSON arguments or result as readable, highlighted HTML.

What is code is decided by field names, which most tools and MCP servers share.
Everything else (output, logs, errors) stays plain.
"""
import json
import re
from html import escape
from typing import Any, Optional

from pygments.lexer import Lexer
from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound

from ui.code_language import find_lexer
from ui.html import highlight_code

MAX_TEXT = 20_000

_PATH_FIELDS = ("path", "file_path", "filepath", "file", "filename")
_FILE_TEXT_FIELDS = {"content", "old_str", "new_str", "old_string", "new_string", "new_content"}
_HASHED_LINE = re.compile(r"(L\d+\|[0-9a-f]{4}\| ?)(.*)")  # read_file with show_hashes


def _lexer_for(tool: str, fields: dict, key: str, text: str) -> Optional[Lexer]:
    if key in ("diff", "patch"):
        return find_lexer(text, "diff")
    if key in ("command", "cmd"):
        return find_lexer(text, "bash")
    if key == "code":
        language = fields.get("language")
        return find_lexer(text, language if isinstance(language, str) else "python" if "python" in tool else "")
    if key in ("stdout", "output") and text.startswith("diff --git "):
        return find_lexer(text, "diff")
    if key in _FILE_TEXT_FIELDS:
        path = next((fields[name] for name in _PATH_FIELDS if isinstance(fields.get(name), str)), "")
        try:
            return get_lexer_for_filename(path, stripnl=False) if path else None
        except ClassNotFound:
            return None
    return None


def _code_html(text: str, lexer: Lexer) -> str:
    lines = [_HASHED_LINE.fullmatch(line) for line in text.split("\n")]
    if not all(lines):
        return f'<span class="code">{highlight_code(text, lexer)}</span>'
    code = highlight_code("\n".join(line.group(2) for line in lines), lexer).split("\n")
    numbered = "\n".join(f'<span class="key">{escape(line.group(1))}</span>{html}' for line, html in zip(lines, code))
    return f'<span class="code">{numbered}</span>'


def parse(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


def failed(result: Any) -> bool:
    value = parse(result)
    return isinstance(value, dict) and bool(value.get("error"))


def summary(value: Any) -> str:
    """One line for the closed card."""
    value = parse(value)
    if isinstance(value, dict):
        text = ", ".join(f"{key}: {item}" for key, item in value.items())
    else:
        text = str(value)
    return " ".join(text[:1000].split())[:200]


def to_html(tool: str, value: Any) -> str:
    value = parse(value)
    room = MAX_TEXT

    def cut(text: str) -> tuple:
        nonlocal room
        kept, room = text[:room], max(0, room - len(text))
        hidden = len(text) - len(kept)
        return kept, f"\n... ({hidden} more characters)" if hidden else ""

    def plain(item: Any) -> str:
        text = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, indent=2, default=str)
        kept, note = cut(text)
        return escape(kept, quote=False) + note

    if not isinstance(value, dict):
        return plain(value)
    parts = []
    for key, item in value.items():
        key = str(key)
        label = f'<span class="key">{escape(key)}:</span>'
        lexer = _lexer_for(tool, value, key, item) if isinstance(item, str) and item else None
        gap = "\n" if isinstance(item, str) and "\n" in item else " "
        if lexer:
            kept, note = cut(item)
            parts.append(f"{label}{gap}{_code_html(kept, lexer)}{note}")
        else:
            parts.append(f"{label}{gap}{plain(item)}")
    return "\n".join(parts)
