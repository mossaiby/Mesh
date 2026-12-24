r"""
markdown-it rules for maths, so that Markdown never touches what is inside:

    inline    $x$   \(x\)
    display   $$x$$   \[x\]   \begin{align} ... \end{align} (and similar)

The HTML holds the escaped LaTeX source in elements of class "math"; the page
typesets those with KaTeX.

A dollar sign follows Pandoc's rule, so prices stay text: no space just inside
the dollars, and no digit right after the closing one.

With env["partial"] set (a reply still being streamed), an opened display formula
that has not been closed yet runs to the end of the text and is shown as source.
Otherwise an unclosed formula is ordinary text.
"""
import re
from html import escape

from markdown_it import MarkdownIt

_BLOCK_OPEN = re.compile(
    r"\$\$|\\\[|\\begin\{((?:equation|align|alignat|gather|multline|eqnarray|flalign)\*?)\}")
_TRAILING = re.compile(r"\s*[.,;:]?\s*$")
_DOLLAR = re.compile(r"\$(?![\s$])((?:\\.|[^\\$])*?(?:\\.|[^\\$\s]))\$(?!\d)", re.DOTALL)
_DOUBLE_DOLLAR = re.compile(r"\$\$((?:\\.|[^\\$])+)\$\$", re.DOTALL)
_BRACKETS = re.compile(r"\\\((.+?)\\\)|\\\[(.+?)\\\]", re.DOTALL)


def _find_close(text: str, close: str) -> int:
    """Position of `close` in `text`, ignoring escaped ones. -1 if absent."""
    if close.startswith("\\end"):
        return text.find(close)
    i = 0
    while i < len(text):
        if text.startswith(close, i):
            return i
        i += 2 if text[i] == "\\" else 1
    return -1


def _block_rule(state, start: int, end: int, silent: bool) -> bool:
    if state.is_code_block(start):
        return False
    first = state.src[state.bMarks[start] + state.tShift[start]:state.eMarks[start]]
    opened = _BLOCK_OPEN.match(first)
    if not opened:
        return False
    environment = opened.group(1)
    if environment:
        close = f"\\end{{{environment}}}"
    else:
        close = "$$" if first.startswith("$$") else "\\]"

    lines = []
    line, rest = start, first[opened.end():]
    while True:
        at = _find_close(rest, close)
        if at >= 0:
            break
        lines.append(rest)
        line += 1
        if line >= end or (not state.isEmpty(line) and state.sCount[line] < state.blkIndent):
            break
        rest = state.getLines(line, line + 1, state.blkIndent, False)

    closed = at >= 0
    if closed:
        tail = rest[at + len(close):]
        if not _TRAILING.match(tail):
            return False  # text follows on the same line: leave it to the inline rule
        lines.append(rest[:at])
    elif not state.env.get("partial"):
        return False
    if silent:
        return True

    source = "\n".join(lines).strip()
    if closed and environment:
        source = f"\\begin{{{environment}}}{source}{close}"
    if closed:
        source += tail.strip()
    state.line = line + 1 if closed else line
    token = state.push("math_block" if closed else "math_open", "", 0)
    token.block = True
    token.content = source
    token.map = [start, state.line]
    return True


def _inline_rule(state, silent: bool) -> bool:
    if state.src[state.pos] not in "$\\":
        return False
    display = False
    match = _BRACKETS.match(state.src, state.pos, state.posMax)
    if match:
        display = match.group(2) is not None
        source = match.group(2) if display else match.group(1)
    else:
        match = _DOUBLE_DOLLAR.match(state.src, state.pos, state.posMax)
        display = match is not None
        match = match or _DOLLAR.match(state.src, state.pos, state.posMax)
        if not match:
            return False
        source = match.group(1)
    if not source.strip():
        return False
    if not silent:
        token = state.push("math_display" if display else "math_inline", "", 0)
        token.content = source.strip()
    state.pos = match.end()
    return True


def _renderer(tag: str, css_class: str):
    def render(self, tokens, idx, options, env):
        return f'<{tag} class="{css_class}">{escape(tokens[idx].content, quote=False)}</{tag}>'
    return render


def add_math(md: MarkdownIt) -> None:
    md.block.ruler.before("fence", "math_block", _block_rule,
                          {"alt": ["paragraph", "reference", "blockquote", "list"]})
    md.inline.ruler.before("escape", "math_inline", _inline_rule)
    md.add_render_rule("math_block", _renderer("div", "math display"))
    md.add_render_rule("math_open", _renderer("div", "math-source"))
    md.add_render_rule("math_display", _renderer("span", "math display"))
    md.add_render_rule("math_inline", _renderer("span", "math"))
