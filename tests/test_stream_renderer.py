"""Streaming replies: finished blocks are printed once, only the last one is live."""
import io
import random

import pytest
from rich.console import Console
from rich.markdown import Markdown

from render.stream_renderer import StreamRenderer, _MarkdownBlocks, split_finished_blocks
from theme import MESH_THEME

DOC = """# Title

Intro with **bold**, `code` and a café.
Second line of it.

## Lists

1. one

2. two
   - nested

   continued
3. three

- a
- b

Setext
------

```python
def f():

    return "# not a heading"
```

---

| a | b |
|---|---|
| 1 | 2 |

> quote
> more

Last paragraph."""


def _console(**kwargs):
    return Console(file=io.StringIO(), width=60, height=12, theme=MESH_THEME, **kwargs)


def _renderer(console):
    renderer = StreamRenderer()
    renderer.console = console
    return renderer


async def _chunks(*items):
    for kind, value in items:
        if isinstance(value, Exception):
            raise value
        yield {"type": kind, "value": value}


def _split(text, seed):
    rng, out = random.Random(seed), []
    while text:
        n = rng.randint(1, 9)
        out.append(("content", text[:n]))
        text = text[n:]
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
async def test_streamed_output_equals_rendering_the_whole_reply(seed, newline):
    source = DOC.replace("\n", newline)
    expected = _console()
    expected.print(Markdown(source))
    console = _console()
    content, reasoning = await _renderer(console).render_stream(_chunks(*_split(source, seed)))
    assert (content, reasoning) == (source, "")
    assert console.file.getvalue() == expected.file.getvalue()


def test_only_the_last_block_stays_pending():
    assert split_finished_blocks("one\n\ntwo\n") == ("one\n\n", "two\n")
    assert split_finished_blocks("one\n\ntw") == ("", "one\n\ntw")  # 'tw' may still become anything
    assert split_finished_blocks("1. a\n\n2") == ("", "1. a\n\n2")
    assert split_finished_blocks("```\na\n\nb\n") == ("", "```\na\n\nb\n")


def test_live_block_never_outgrows_the_window():
    console = _console()
    source = "```\n" + "\n".join(f"line {i}" for i in range(100)) + "\n```\n"
    console.print(_MarkdownBlocks(source, None, True, clip=True), end="")
    lines = console.file.getvalue().splitlines()
    assert len(lines) == 10
    assert "lines above" in lines[0]
    assert any("line 99" in line for line in lines)


@pytest.mark.asyncio
async def test_text_received_before_an_error_is_kept():
    console = _console()
    with pytest.raises(RuntimeError):
        await _renderer(console).render_stream(_chunks(("content", "partial"), ("content", RuntimeError("x"))))
    assert "partial" in console.file.getvalue()


@pytest.mark.asyncio
async def test_reasoning_is_shown_only_in_debug_mode():
    items = [("reasoning", "think\n\n"), ("reasoning", "more"), ("content", "answer")]
    console = _console()
    assert await _renderer(console).render_stream(_chunks(*items)) == ("answer", "think\n\nmore")
    assert console.file.getvalue().split() == ["answer"]

    console = _console()
    await _renderer(console).render_stream(_chunks(*items), debug_mode=True)
    assert [line.strip() for line in console.file.getvalue().splitlines()] == ["think", "", "more", "", "answer"]
