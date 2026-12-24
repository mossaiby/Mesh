"""The graphical front end: server access rules, message flow and HTML escaping."""
import asyncio
import contextlib
import html
import json
import re
import socket
import sys
import types

import aiohttp
import pytest

from theme import console, redirect_console
from ui.html import ConsoleStream, ansi_to_html, markdown_to_html, split_markdown
from ui import tool_text
from ui.web import WebUI


class _Engine:
    def __init__(self):
        self.interrupted = 0
        self.current_mode = "build"
        self.session_prompt_tokens = self.session_completion_tokens = 0
        self.session_cost_usd = 0.0
        self.config_mgr = types.SimpleNamespace(config=types.SimpleNamespace(models={}, active_model="m"))
        self.prompt_session = types.SimpleNamespace(history=None, get_history_entries=lambda limit: [(None, "old")])

    def interrupt(self):
        self.interrupted += 1


@contextlib.asynccontextmanager
async def _server():
    ui = WebUI(_Engine())
    await ui.start()
    try:
        async with aiohttp.ClientSession() as http:
            yield ui, http
    finally:
        await ui.stop()


@contextlib.asynccontextmanager
async def _page(ui, http):
    origin = f"http://127.0.0.1:{ui.port}"
    async with http.ws_connect(f"{origin}/ws", origin=origin) as socket:
        await socket.send_str(ui.token)
        yield socket


async def _until(socket, kind):
    """Reads messages up to the first of `kind`; returns all of them."""
    seen = []
    while not seen or seen[-1]["t"] != kind:
        seen.append(await socket.receive_json(timeout=5))
    return seen


# --- who may connect ---

@pytest.mark.asyncio
async def test_only_our_own_page_with_the_token_can_connect():
    async with _server() as (ui, http):
        base = f"http://127.0.0.1:{ui.port}"
        assert ui._runner.addresses[0][0] == "127.0.0.1"

        for origin in (None, "http://evil.example", "http://127.0.0.1:1"):
            with pytest.raises(aiohttp.WSServerHandshakeError):
                await http.ws_connect(f"{base}/ws", origin=origin)

        async with http.get(base, headers={"Host": f"evil.example:{ui.port}"}) as response:
            assert response.status == 403
        async with http.get(base) as response:
            assert response.status == 200
            assert "script-src 'self'" in response.headers["Content-Security-Policy"]
            assert ui.token not in await response.text()

        async with http.ws_connect(f"{base}/ws", origin=base) as socket:
            await socket.send_str("wrong")
            assert (await socket.receive(timeout=5)).type == aiohttp.WSMsgType.CLOSE
            assert socket.close_code == 4401
        assert not ui._clients


# --- conversation ---

@pytest.mark.asyncio
async def test_prompt_round_trip_and_replay_for_a_reloaded_page():
    async with _server() as (ui, http):
        async with _page(ui, http) as page:
            assert (await _until(page, "state"))[0] == {"t": "reset", "history": ["old"]}
            waiting = asyncio.create_task(ui.read_prompt(ui.engine))
            await page.send_json({"t": "nonsense"})
            await page.send_json({"t": "prompt", "text": "  hello "})
            assert await asyncio.wait_for(waiting, 5) == "hello"

            async def chunks():
                for value in ("First.\n\nSec", "ond.\n\n", "See [x][1].\n\n", "[1]: http://e.com\n"):
                    yield {"type": "content", "value": value}

            content, _ = await ui.render_stream(chunks())
            assert content.startswith("First.") and content.endswith("e.com\n")

        async with _page(ui, http) as page:
            seen = await _until(page, "state")
            assert {"t": "user", "text": "hello"} in seen
            assert [m["html"] for m in seen if m["t"] == "block"][0] == "<p>First.</p>\n"
            assert 'href="http://e.com"' in next(m for m in seen if m["t"] == "whole")["html"]
            assert ui._tails == {}


@pytest.mark.asyncio
async def test_answers_are_checked_against_the_options():
    async with _server() as (ui, http):
        async with _page(ui, http) as page:
            await _until(page, "state")

            async def answer(question, value):
                task = asyncio.create_task(question)
                message = (await _until(page, "ask"))[-1]
                await page.send_json({"t": "answer", "id": message["id"], "value": value})
                return await asyncio.wait_for(task, 5)

            options = ["Allow Once", "Deny"]
            assert await answer(ui.ask("?", options, allow_custom=False), "Allow Once") == "Allow Once"
            assert await answer(ui.ask("?", options, allow_custom=False), "Allow everything") is None
            assert await answer(ui.ask("?", options, allow_custom=False), None) is None
            assert await answer(ui.ask("?", options), "something else") == "something else"
            assert await answer(ui.pick("?", ["a"]), "b") is None
            assert await answer(ui.confirm("?", "Continue", "Stop"), "yes") is False
            assert await answer(ui.confirm("?", "Continue", "Stop"), True) is True
            assert ui._questions == {}


@pytest.mark.asyncio
async def test_stop_returns_queued_messages_and_interrupts():
    async with _server() as (ui, http):
        async with _page(ui, http) as page:
            await _until(page, "state")
            await page.send_json({"t": "prompt", "text": "later"})
            await page.send_json({"t": "stop"})
            assert (await _until(page, "restore"))[-1]["text"] == "later"
            assert ui.engine.interrupted == 1 and not ui._prompts


@pytest.mark.asyncio
async def test_closing_the_window_cancels_questions_and_ends_the_prompt_loop():
    async with _server() as (ui, _):
        question = asyncio.create_task(ui.ask("Allow?", ["Allow", "Deny"], allow_custom=False))
        await asyncio.sleep(0)
        ui.quit()
        assert await question is None
        assert await ui.ask("Allow?", ["Allow"]) is None
        with pytest.raises(EOFError):
            await ui.read_prompt(ui.engine)


@pytest.mark.asyncio
async def test_interrupting_a_command_keeps_mesh_running():
    from engine import MeshEngine
    engine = MeshEngine.__new__(MeshEngine)
    engine._current_turn_task = None

    async def dispatch(text):
        await asyncio.sleep(30 if text == "/slow" else 0)
        return text != "/unknown"

    engine.cmd_registry = types.SimpleNamespace(dispatch=dispatch)
    asyncio.get_running_loop().call_later(0.05, engine.interrupt)
    assert await asyncio.wait_for(engine._run_command("/slow"), 5) is True
    assert await engine._run_command("/unknown") is False
    engine.interrupt()  # nothing running: no effect


# --- HTML ---

def test_model_text_cannot_inject_html_or_load_images():
    html = markdown_to_html('<img src=x onerror=1> ![a"b](http://e.com/p?secret) [l](javascript:alert(1))')
    assert "<img" not in html and 'href="javascript' not in html
    assert '<a href="http://e.com/p?secret"' in html
    assert "<script" not in markdown_to_html("```python\n<script>\n```\n```x<y\n<script>\n```")


def test_console_output_becomes_escaped_html():
    assert ansi_to_html("\x1b[1;31m<b>\x1b[0m ok") == '<span style="color:var(--ansi1);font-weight:600">&lt;b&gt;</span> ok'
    out = []
    before = console.file
    restore = redirect_console(ConsoleStream(out.append), width=70)
    try:
        console.print("[error]a < b[/error]")
        console.print("no newline yet", end="")
        assert console.width == 70 and len(out) == 1
    finally:
        restore()
    assert "a &lt; b" in out[0] and "var(--ansi1)" in out[0]
    assert console.file is before


# --- maths ---

@pytest.mark.parametrize("source, expected", [
    ("Let $a_1 * b_2$ and \\(c_1 * d\\).",
     '<p>Let <span class="math">a_1 * b_2</span> and <span class="math">c_1 * d</span>.</p>\n'),
    ("so $$x<y$$ holds", '<p>so <span class="math display">x&lt;y</span> holds</p>\n'),
    ("text\n$$\na\n- b\n\n= c\n$$\nmore",
     '<p>text</p>\n<div class="math display">a\n- b\n\n= c</div><p>more</p>\n'),
    ("\\[ K u = f \\].", '<div class="math display">K u = f.</div>'),
    ("\\begin{align}\na &= b \\\\\nc &= d\n\\end{align}",
     '<div class="math display">\\begin{align}a &amp;= b \\\\\nc &amp;= d\\end{align}</div>'),
    ("- item\n  $$\n  x\n  $$\n- next",
     '<ul>\n<li>item<div class="math display">x</div></li>\n<li>next</li>\n</ul>\n'),
])
def test_maths_is_kept_away_from_markdown(source, expected):
    assert markdown_to_html(source) == expected


@pytest.mark.parametrize("source", [
    "It costs $5 and then $10.", "From $5-$10 a month", "`$HOME` and `$PATH`", "```sh\necho $A $B\n$$\n```",
    "\\$x\\$", "a $ b $ c", "$$\nnever closed\n\nmore *text*", "an open \\(x",
])
def test_ordinary_dollars_are_not_maths(source):
    assert "math" not in markdown_to_html(source)


def test_streamed_display_formula_stays_in_one_block():
    source = "Intro.\n\n$$\na\n\n- b\n$$\n\nAfter.\n"
    finished, pending = [], ""
    for char in source:
        pending += char
        if char == "\n":
            done, pending = split_markdown(pending)
            finished.append(done)
    assert [part for part in finished if part] == ["Intro.\n\n", "$$\na\n\n- b\n$$\n\n"]
    assert markdown_to_html("$$\na_1\n", partial=True) == '<div class="math-source">a_1</div>'


@pytest.mark.asyncio
async def test_katex_is_served_locally():
    async with _server() as (ui, http):
        for name in ("katex.min.js", "katex.min.css", "fonts/KaTeX_Main-Regular.woff2"):
            async with http.get(f"http://127.0.0.1:{ui.port}/katex/{name}") as response:
                assert response.status == 200
                assert "Content-Security-Policy" in response.headers
        async with http.get(f"http://127.0.0.1:{ui.port}/katex/..%2f..%2f..%2fconfig.json") as response:
            assert response.status in (403, 404)


# --- code highlighting ---

@pytest.mark.parametrize("fence", [
    "```python\nx = 1\n```", "```Python title=a\nx = 1\n```", "```{python}\nx = 1\n```", "```python:src/main.py\nx = 1\n```",
    "```python,linenos\nx = 1\n```", '```jsonc\n{"a": 1} // note\n```', "```\ndef f(x):\n    return x\n```",
    "```\nimport numpy as np\n```", '```\n{"a": [1, 2]}\n```', "```\n#include <vector>\nint x;\n```",
    "```\nconst a = () => 1;\n```", "```\npip install mesh\n```", "```\nSELECT a FROM b\n```",
])
def test_code_is_highlighted(fence):
    assert "<span class=" in markdown_to_html(fence)


@pytest.mark.parametrize("text", [
    "+---+    +---+\n| A | -> | B |\n+---+    +---+", "Just a note.\nFor example: this one.", "src/\n  main.py\n  ui/",
    "2026-01-01 10:00 INFO import finished", "Result: 42", "<not json", "[1] first reference",
])
def test_plain_text_blocks_stay_plain(text):
    assert "<span" not in markdown_to_html(f"```\n{text}\n```")
    assert "<span" not in markdown_to_html(f"```nosuchlanguage\n{text}\n```")


# --- tool cards ---

def _shown(tool, **fields):
    markup = tool_text.to_html(tool, json.dumps(fields))
    return markup, html.unescape(re.sub(r"<[^>]+>", "", markup))


@pytest.mark.parametrize("tool, fields", [
    ("write_file", {"path": "a.py", "content": "def f():\n    return 1\n"}),
    ("edit_file", {"path": "src/a.cpp", "old_str": "int x;", "new_str": "float x;"}),
    ("read_file", {"path": "a.py", "content": "L1|a3f1| def f():\nL2|00ff|     return '<b>'"}),
    ("edit_file", {"status": "success", "diff": "--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y"}),
    ("execute_python", {"code": "print(1)"}),
    ("shell", {"command": "cd src && echo $HOME"}),
    ("shell", {"stdout": "diff --git a/x b/x\n+y"}),
])
def test_code_in_tool_cards_is_highlighted_without_changing_it(tool, fields):
    markup, text = _shown(tool, **fields)
    assert re.search(r'class="code">.*<span class="[a-z]', markup, re.DOTALL)
    assert "<b>" not in markup
    for value in fields.values():
        assert value in text


def test_other_tool_text_stays_plain_and_escaped():
    for fields in ({"stdout": "def f(): pass"}, {"url": "http://x", "content": "import this"},
                   {"path": "notes.unknown", "content": "x = 1"}, {"error": "<script>"}, {"path": 3, "content": "x"}):
        markup, text = _shown("some_tool", **fields)
        assert 'class="code"' not in markup and "<script" not in markup
        assert str(list(fields.values())[-1]) in text
    assert tool_text.to_html("t", "{broken <b>") == "{broken &lt;b&gt;"
    assert tool_text.failed('{"error": "no"}') and not tool_text.failed('{"error": null}') and not tool_text.failed("x")
    assert tool_text.summary('{"path": "a", "text": "x\\ny"}') == "path: a, text: x y"


def test_long_tool_text_is_cut():
    _, text = _shown("write_file", path="a.py", content="x = 1\n" * 10_000, note="tail")
    assert "more characters)" in text and len(text) < tool_text.MAX_TEXT + 200


# --- leaving ---

@pytest.mark.skipif(sys.platform != "win32", reason="asyncio's Windows event loop")
@pytest.mark.asyncio
async def test_a_connection_dropped_on_exit_prints_no_traceback(monkeypatch, caplog):
    failures = []

    def shutdown(self, how):
        failures.append(how)
        raise ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host")

    async with _server() as (ui, http):
        async with http.get(f"http://127.0.0.1:{ui.port}/style.css") as response:
            await response.read()
        monkeypatch.setattr(socket.socket, "shutdown", shutdown)
    await asyncio.sleep(0.05)
    assert failures and "Exception in callback" not in caplog.text

    # Anything else is still reported.
    def broken():
        raise ConnectionResetError("elsewhere")

    asyncio.get_running_loop().call_soon(broken)
    await asyncio.sleep(0.05)
    assert "Exception in callback" in caplog.text and "elsewhere" in caplog.text
