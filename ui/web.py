"""
The graphical front end: a page served to this computer only, shown in its own
window (ui/window.py) or in a browser tab.

Whoever can talk to the server can run commands through Mesh, so it listens on
127.0.0.1 only, rejects foreign Host and Origin headers (DNS rebinding, other web
sites), and accepts a WebSocket only after it presents this run's random token.
"""
import asyncio
import hmac
import itertools
import json
import secrets
import sys
import threading
import time
import webbrowser
from collections import deque
from importlib.util import find_spec
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from aiohttp import WSMsgType, web

from config import APP_ROOT
from theme import console, redirect_console
from ui import UI, set_ui
from ui.html import ConsoleStream, has_link_definitions, highlight_css, markdown_to_html, split_markdown

STATIC_DIR = Path(__file__).parent / "static"
STATIC_FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
                "/style.css": ("style.css", "text/css")}
TRANSCRIPT_LIMIT = 20_000      # messages kept for a page that reloads
CLIENT_BACKLOG = 5_000         # a page this far behind is dropped; it reconnects
MAX_TOOL_TEXT = 20_000
MIN_REDRAW_SECONDS = 0.06


def _readable(text: Any) -> str:
    """Formats a tool's JSON arguments or result for reading."""
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, default=str)
    try:
        value = json.loads(text)
    except ValueError:
        value = text
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            if isinstance(item, str):
                parts.append(f"{key}:\n{item}" if "\n" in item else f"{key}: {item}")
            else:
                parts.append(f"{key}: {json.dumps(item, ensure_ascii=False, indent=2)}")
        text = "\n".join(parts)
    elif not isinstance(value, str):
        text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) > MAX_TOOL_TEXT:
        text = f"{text[:MAX_TOOL_TEXT]}\n... ({len(text) - MAX_TOOL_TEXT} more characters)"
    return text


def _failed(result: Any) -> bool:
    try:
        value = json.loads(result)
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and bool(value.get("error"))


class _StreamView:
    """One streamed block of reasoning or reply text on the page. Finished Markdown
    blocks are sent once; only the block still being written is sent again."""

    def __init__(self, ui: "WebUI", kind: str, expanded: bool):
        self.ui = ui
        self.id = ui.new_id()
        self.source = ""
        self.pending = ""
        self.started = time.monotonic()
        self._next_redraw = 0.0
        self._timer: Optional[asyncio.TimerHandle] = None
        ui.post({"t": "stream", "id": self.id, "kind": kind, "expanded": expanded}, keep=True)

    def feed(self, text: str) -> None:
        self.source += text
        self.pending = (self.pending + text).replace("\r\n", "\n")
        if "\n" in text:
            finished, rest = split_markdown(self.pending)
            if finished:
                self.pending = rest
                self.ui.post({"t": "block", "id": self.id, "html": markdown_to_html(finished)}, keep=True)
                self._next_redraw = 0.0
        if self._timer is None:
            delay = max(0.0, self._next_redraw - time.monotonic())
            if delay:
                self._timer = asyncio.get_running_loop().call_later(delay, self._redraw)
            else:
                self._redraw()

    def _redraw(self) -> None:
        self._timer = None
        begun = time.monotonic()
        self.ui.post_tail(self.id, markdown_to_html(self.pending, partial=True))
        now = time.monotonic()
        # A huge code block takes longer to highlight: redraw it less often.
        self._next_redraw = now + max(MIN_REDRAW_SECONDS, 5 * (now - begun))

    def finish(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self.ui.post_tail(self.id, "")
        if has_link_definitions(self.source):
            # A link may use a definition that arrived later, so render it all again.
            self.ui.post({"t": "whole", "id": self.id, "html": markdown_to_html(self.source)}, keep=True)
        elif self.pending.strip():
            self.ui.post({"t": "block", "id": self.id, "html": markdown_to_html(self.pending)}, keep=True)
        self.ui.post({"t": "close", "id": self.id, "seconds": round(time.monotonic() - self.started)}, keep=True)


class WebUI(UI):
    def __init__(self, engine: Any):
        self.engine = engine
        self.token = secrets.token_urlsafe(32)
        self.closing = False
        self.port = 0
        self._ids = itertools.count(1)
        self._transcript: deque = deque(maxlen=TRANSCRIPT_LIMIT)
        self._tails: Dict[int, str] = {}
        self._questions: Dict[int, Tuple[dict, asyncio.Future]] = {}
        self._clients: Dict[asyncio.Queue, web.WebSocketResponse] = {}
        self._prompts: deque = deque()
        self._busy = True

    # --- server ---------------------------------------------------------

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread = threading.get_ident()
        self._prompt_ready = asyncio.Event()

        app = web.Application(middlewares=[self._guard])
        for route in STATIC_FILES:
            app.router.add_get(route, self._serve_static)
        app.router.add_get("/highlight.css", self._serve_highlight_css)
        app.router.add_static("/katex", STATIC_DIR / "katex")
        app.router.add_get("/ws", self._serve_socket)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=1.0)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        self.post({"t": "bye"})
        await asyncio.sleep(0.2)  # let the last messages out
        for socket in list(self._clients.values()):
            await socket.close()
        await self._runner.cleanup()

    @property
    def url(self) -> str:
        # In the fragment, the token is never sent in a request or a Referer header.
        return f"http://127.0.0.1:{self.port}/#{self.token}"

    @web.middleware
    async def _guard(self, request: web.Request, handler) -> web.StreamResponse:
        if request.headers.get("Host") != f"127.0.0.1:{self.port}":
            raise web.HTTPForbidden()
        response = await handler(request)
        if not response.prepared:
            response.headers.update({
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    f"connect-src 'self' ws://127.0.0.1:{self.port}; img-src data:; font-src 'self'; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "no-store",
            })
        return response

    async def _serve_static(self, request: web.Request) -> web.Response:
        name, content_type = STATIC_FILES[request.path]
        return web.Response(text=(STATIC_DIR / name).read_text(encoding="utf-8"), content_type=content_type)

    async def _serve_highlight_css(self, request: web.Request) -> web.Response:
        return web.Response(text=highlight_css(), content_type="text/css")

    async def _serve_socket(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Origin") != f"http://127.0.0.1:{self.port}":
            raise web.HTTPForbidden()
        socket = web.WebSocketResponse(heartbeat=30)
        await socket.prepare(request)
        try:
            token = await socket.receive_str(timeout=10)
        except (asyncio.TimeoutError, TypeError):
            token = ""
        if not hmac.compare_digest(token.encode(), self.token.encode()):
            await socket.close(code=4401)
            return socket

        queue: asyncio.Queue = asyncio.Queue()
        for message in self._snapshot():
            queue.put_nowait(message)
        self._clients[queue] = socket
        writer = asyncio.create_task(self._write_to(socket, queue))
        try:
            async for message in socket:
                if message.type == WSMsgType.TEXT:
                    try:
                        self._receive(json.loads(message.data), queue)
                    except (ValueError, KeyError, TypeError, AttributeError):
                        pass  # not something our page sends
        finally:
            self._clients.pop(queue, None)
            writer.cancel()
        return socket

    @staticmethod
    async def _write_to(socket: web.WebSocketResponse, queue: asyncio.Queue) -> None:
        try:
            while True:
                await socket.send_json(await queue.get())
        except ConnectionError:
            pass  # the page is gone; its reader ends too

    # --- messages to the page -------------------------------------------

    def new_id(self) -> int:
        return next(self._ids)

    def post(self, message: dict, keep: bool = False) -> None:
        """Sends a message to every open page. With `keep`, a page that loads later
        gets it too. Safe to call from any thread."""
        if threading.get_ident() != self._thread:
            self._loop.call_soon_threadsafe(self.post, message, keep)
            return
        if keep:
            self._transcript.append(message)
        for queue, socket in list(self._clients.items()):
            if queue.qsize() > CLIENT_BACKLOG:
                del self._clients[queue]
                asyncio.ensure_future(socket.close())
            else:
                queue.put_nowait(message)

    def post_tail(self, stream_id: int, html: str) -> None:
        if html:
            self._tails[stream_id] = html
        else:
            self._tails.pop(stream_id, None)
        self.post({"t": "tail", "id": stream_id, "html": html})

    def _snapshot(self) -> List[dict]:
        return [
            {"t": "reset", "history": self._history()},
            *self._transcript,
            *({"t": "tail", "id": i, "html": html} for i, html in self._tails.items()),
            *(message for message, _ in self._questions.values()),
            self._state(),
        ]

    def _state(self) -> dict:
        engine = self.engine
        try:
            config = engine.config_mgr.config
            model = config.models.get(config.active_model)
            name = model.name if model else config.active_model
        except AttributeError:
            name = ""
        return {
            "t": "state", "busy": self._busy, "queued": list(self._prompts), "model": name,
            "mode": engine.current_mode, "tokens_in": engine.session_prompt_tokens,
            "tokens_out": engine.session_completion_tokens, "cost": engine.session_cost_usd,
        }

    def _history(self) -> List[str]:
        return [text for _, text in self.engine.prompt_session.get_history_entries(limit=200)]

    # --- messages from the page -----------------------------------------

    def _receive(self, message: dict, client: asyncio.Queue) -> None:
        kind = message["t"]
        if kind == "prompt":
            text = message["text"].strip()
            if text:
                self._prompts.append(text)
                self._prompt_ready.set()
                self._remember(text)
                self.post(self._state())
        elif kind == "answer":
            _, future = self._questions[message["id"]]
            answer = message["value"]
            if not future.done() and (answer is None or isinstance(answer, (str, bool))):
                future.set_result(answer)
        elif kind == "stop":
            if self._prompts:  # hand messages that have not started back to the user
                client.put_nowait({"t": "restore", "text": "\n".join(self._prompts)})
                self._prompts.clear()
            self.engine.interrupt()
            self.post(self._state())
        elif kind == "size":
            console.width = max(40, min(500, int(message["cols"])))
        elif kind == "complete":
            client.put_nowait({"t": "completions", "seq": message["seq"],
                               "items": self._completions(message["text"])})

    def _remember(self, text: str) -> None:
        history = self.engine.prompt_session.history
        if history is not None:
            try:
                history.append_string(text)
            except OSError:
                pass

    def _completions(self, text: str) -> List[dict]:
        completer = getattr(self.engine.prompt_session, "completer", None)
        if completer is None:
            return []
        from prompt_toolkit.document import Document
        found = completer.get_completions(Document(text, len(text)), None)
        return [
            {"text": c.text, "start": c.start_position, "display": c.display_text, "meta": c.display_meta_text}
            for c in itertools.islice(found, 60)
        ]

    # --- UI -------------------------------------------------------------

    @property
    def interactive(self) -> bool:
        return True

    async def read_prompt(self, engine: Any) -> str:
        self._busy = False
        self.post(self._state())
        while not self._prompts:
            if self.closing:
                raise EOFError()
            self._prompt_ready.clear()
            await self._prompt_ready.wait()
        text = self._prompts.popleft()
        self._busy = True
        self.post({"t": "user", "text": text}, keep=True)
        self.post(self._state())
        return text

    async def _question(self, kind: str, question: str, **details: Any) -> Any:
        if self.closing:
            return None
        question_id = self.new_id()
        future = self._loop.create_future()
        message = {"t": "ask", "id": question_id, "kind": kind, "question": question, **details}
        self._questions[question_id] = (message, future)
        self.post(message)
        answer = None
        try:
            answer = await future
            return answer
        finally:
            del self._questions[question_id]
            shown = {None: "Cancelled", True: details.get("yes"), False: details.get("no")}.get(answer, answer)
            self.post({"t": "answered", "id": question_id, "question": question, "answer": shown}, keep=True)

    async def ask(self, question: str, options: Optional[List[str]] = None,
                  allow_custom: bool = True) -> Optional[str]:
        choices = [str(option) for option in options or []]
        custom = allow_custom or not choices
        answer = await self._question("ask", question, options=choices, custom=custom)
        return answer if isinstance(answer, str) and (custom or answer in choices) else None

    async def pick(self, title: str, items: List[str], initial: int = 0) -> Optional[str]:
        if not items:
            return None
        answer = await self._question("pick", title, options=items, initial=initial)
        return answer if answer in items else None

    async def ask_text(self, label: str) -> Optional[str]:
        answer = await self._question("text", label)
        return answer.strip() if isinstance(answer, str) else None

    async def confirm(self, question: str, yes: str, no: str) -> bool:
        return await self._question("confirm", question, yes=yes, no=no) is True

    async def render_stream(self, chunks: AsyncGenerator[Dict[str, Any], None],
                            debug_mode: bool = False) -> Tuple[str, str]:
        texts = {"content": "", "reasoning": ""}
        view: Optional[_StreamView] = None
        current = ""
        try:
            async for chunk in chunks:
                kind, value = chunk["type"], chunk["value"]
                if kind not in texts or not value:
                    continue
                texts[kind] += value
                if kind != current:
                    if not value.strip():
                        continue  # do not open an empty block for stray whitespace
                    if view:
                        view.finish()
                    view, current = _StreamView(self, kind, expanded=debug_mode), kind
                view.feed(value)
        finally:
            if view:
                view.finish()
        return texts["content"], texts["reasoning"]

    def tool_call(self, name: str, args: str, debug_mode: bool = False) -> int:
        call_id = self.new_id()
        self.post({"t": "tool", "id": call_id, "name": name, "args": _readable(args or "{}"),
                   "expanded": debug_mode}, keep=True)
        return call_id

    def tool_result(self, handle: int, name: str, result: Any, debug_mode: bool = False) -> None:
        self.post({"t": "tool_result", "id": handle, "result": _readable(result),
                   "failed": _failed(result)}, keep=True)
        self.post(self._state())

    def clear(self) -> None:
        self._transcript.clear()
        self.post({"t": "clear"})

    def quit(self) -> None:
        """The window was closed: abandon whatever is running and leave the prompt loop."""
        self.closing = True
        self._prompts.clear()
        for _, future in list(self._questions.values()):
            if not future.done():
                future.set_result(None)
        self.engine.interrupt()
        self._prompt_ready.set()


async def _open_window(url: str) -> Optional[asyncio.subprocess.Process]:
    """Starts the native window as its own process, because GUI toolkits insist on
    a main thread, which here belongs to the engine. None if it cannot be shown."""
    if find_spec("webview") is None:
        return None
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "ui.window", cwd=APP_ROOT, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    process.stdin.write(url.encode() + b"\n")  # not an argument: process lists are public
    try:
        await process.stdin.drain()
    except ConnectionError:
        pass
    process.stdin.close()
    return process


async def run_gui(engine: Any, use_browser: bool = False, **run_args: Any) -> None:
    """Runs the engine with the graphical front end until either of them quits."""
    ui = WebUI(engine)
    await ui.start()
    main_task = asyncio.current_task()
    window = None if use_browser else await _open_window(ui.url)

    def open_browser(reason: str = "") -> None:
        print(f"{reason}Mesh is running at {ui.url}\nPress Ctrl+C here to quit.", flush=True)
        webbrowser.open(ui.url)

    async def follow_window() -> None:
        if await window.wait() != 0:
            open_browser("The Mesh window could not be opened, using the browser instead.\n")
            return
        ui.quit()
        await asyncio.sleep(10)
        main_task.cancel()  # something ignores the interruption

    if window is None:
        open_browser("" if use_browser else "pywebview is not installed, using the browser instead.\n")
        follower = None
    else:
        follower = asyncio.create_task(follow_window())

    restore_console = redirect_console(
        ConsoleStream(lambda html: ui.post({"t": "out", "html": html}, keep=True)), width=100)
    set_ui(ui)
    try:
        await engine.run(**run_args)
    except asyncio.CancelledError:
        if not ui.closing:
            raise
    finally:
        restore_console()
        set_ui(None)
        if follower:
            follower.cancel()
        await ui.stop()
        if window and window.returncode is None:
            window.terminate()
            await window.wait()
