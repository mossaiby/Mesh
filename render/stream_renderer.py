from typing import Any, AsyncGenerator, Dict, Optional, Tuple

from markdown_it import MarkdownIt
from rich.live import Live
from rich.markdown import Markdown
from rich.segment import Segment
from rich.styled import Styled
from rich.text import Text
from theme import console

# Same dialect as rich.markdown.Markdown, so block boundaries match what it draws.
_block_parser = MarkdownIt().enable("strikethrough").enable("table")

# Rich draws these with a blank line of their own above them.
_SELF_SEPARATING = {"bullet_list_open", "ordered_list_open", "blockquote_open", "table_open"}


def _top_level_blocks(source: str, parser: MarkdownIt = _block_parser) -> list:
    return [t for t in parser.parse(source, {"partial": True}) if t.level == 0 and t.nesting >= 0 and t.map]


def split_finished_blocks(source: str, parser: MarkdownIt = _block_parser) -> Tuple[str, str]:
    """
    Splits streamed Markdown into (finished, pending). Every top-level block but
    the last is finished: later text can only extend the last one. A line that is
    still arriving is not used to decide, because it can turn out to be something
    else (a lone "2" becoming the list item "2. ...").
    """
    complete = source[:source.rfind("\n") + 1]
    blocks = _top_level_blocks(complete, parser)
    if len(blocks) < 2:
        return "", source
    lines = complete.split("\n")
    cut = sum(len(line) + 1 for line in lines[:blocks[-1].map[0]])
    return source[:cut], source[cut:]


class _MarkdownBlocks:
    """Markdown blocks, preceded by the blank line that separates them from
    earlier output. With `clip`, only the last rows that fit the window are drawn."""

    def __init__(self, source: str, style: Optional[str], separate: bool, clip: bool = False):
        self.source = source
        self.style = style
        blocks = _top_level_blocks(source)
        self.separate = separate and bool(blocks) and blocks[0].type not in _SELF_SEPARATING
        self.clip = clip

    def __rich_console__(self, console, options):
        markdown: Any = Markdown(self.source)
        if self.style:
            markdown = Styled(markdown, self.style)
        if not self.clip:
            if self.separate:
                yield Segment.line()
            yield markdown
            return

        lines = console.render_lines(markdown, options.update(height=None), pad=False)
        if self.separate:
            lines.insert(0, [])
        # A live region must stay shorter than the window: the cursor cannot move
        # above the top row to erase what has already scrolled away.
        room = max(1, console.size.height - 2)
        if len(lines) > room:
            hidden = len(lines) - room + 1
            note = Text(f"... ({hidden} lines above, shown when this block is complete)",
                        style="dim italic", no_wrap=True, overflow="ellipsis")
            lines = console.render_lines(note, options, pad=False)[:1] + lines[hidden:]
        for line in lines:
            yield from line
            yield Segment.line()


class StreamRenderer:
    """
    Renders a streamed reply without redrawing all of it. Finished Markdown blocks
    are printed once, permanently, and scroll away like normal output; only the
    block still being written is kept in a small live region below them.

    Limitation: a reference-style link ([text][1]) resolves only if its definition
    is in the same block, since blocks are printed before later text is known.
    """

    def __init__(self):
        self.console = console

    async def render_stream(
        self,
        async_chunk_generator: AsyncGenerator[Dict[str, Any], None],
        debug_mode: bool = False
    ) -> Tuple[str, str]:
        """
        Consumes chunks (reasoning & content) and streams them cleanly.
        Displays "Waiting..." until the first token arrives.
        Displays "Thinking..." in /debug off mode while reasoning models stream CoT tokens.

        In debug mode, the Chain-of-Thought (CoT) reasoning is rendered in dim Markdown
        and is ALWAYS preserved on screen, even when directly followed by tool execution.

        Text received before an error or a cancellation also stays on screen.

        Returns: (accumulated_content, accumulated_reasoning)
        """
        accumulated = {"content": "", "reasoning": ""}
        current = "content"   # kind of text held in `pending`
        pending = ""          # received but not yet printed permanently
        separate = False      # whether the next block needs a blank line before it

        def commit(source: str, rest: str) -> None:
            """Prints `source` permanently above the live region, which now shows `rest`."""
            nonlocal pending, separate
            pending = rest
            blocks = _top_level_blocks(source)
            if not blocks:
                show_pending()
                return
            finished = _MarkdownBlocks(source, style(), separate)
            separate = blocks[-1].type != "hr"  # Rich puts no blank line after a rule
            show_pending()
            self.console.print(finished)

        def style() -> Optional[str]:
            return "dim" if current == "reasoning" else None

        def show_pending() -> None:
            if pending.strip():
                live.update(_MarkdownBlocks(pending, style(), separate, clip=True))
            else:
                live.update(Text(""))

        with Live(
            Text("Waiting...", style="dim italic"),
            console=self.console,
            refresh_per_second=12,
            vertical_overflow="crop",
            transient=True
        ) as live:
            try:
                async for chunk in async_chunk_generator:
                    kind, value = chunk["type"], chunk["value"]
                    if kind not in accumulated or not value:
                        continue
                    accumulated[kind] += value

                    if kind == "reasoning" and not debug_mode:
                        if not accumulated["content"].strip():
                            live.update(Text("Thinking...", style="dim italic"))
                        continue

                    if kind != current:
                        commit(pending, "")
                        current = kind

                    pending = (pending + value).replace("\r\n", "\n")
                    if "\n" in value:
                        finished, rest = split_finished_blocks(pending)
                        if finished:
                            commit(finished, rest)
                    if pending.strip():
                        show_pending()
            finally:
                commit(pending, "")

        return accumulated["content"], accumulated["reasoning"]
