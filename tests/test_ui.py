"""The UI boundary: everything interactive goes through ui.get_ui()."""
import io
import re
from pathlib import Path

import pytest

import commands.model_commands as mc
import ui.terminal as term
from guard import SafetyGuard
from theme import console
from tools.ask_tool import AskUserTool
from tools.permissions import PermissionManager
from ui import UI, get_ui, set_ui

ROOT = Path(__file__).parent.parent


class ScriptedUI(UI):
    """A front end that is not a terminal: records what it is asked and replays answers."""
    interactive = True

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def _next(self, what):
        self.asked.append(what)
        return self.answers.pop(0)

    async def read_prompt(self, engine):
        return self._next("prompt")

    async def ask(self, question, options=None, allow_custom=True):
        return self._next((question, options))

    async def pick(self, title, items, initial=0):
        return self._next((title, items))

    async def ask_text(self, label):
        return self._next(label)

    async def confirm(self, question, yes, no):
        return self._next(question)

    async def render_stream(self, chunks, debug_mode=False):
        return "".join([c["value"] async for c in chunks]), ""

    def tool_call(self, name, args, debug_mode=False):
        self.asked.append(name)

    def tool_result(self, handle, name, result, debug_mode=False):
        self.asked.append(result)

    def clear(self):
        self.asked.append("clear")


@pytest.fixture
def use_ui():
    yield lambda ui: (set_ui(ui), ui)[1]
    set_ui(None)


@pytest.fixture
def keys(monkeypatch):
    """Feeds key presses to the terminal UI and captures what it prints."""
    def feed(*presses):
        queue = list(presses)

        def read():
            key = queue.pop(0)
            if isinstance(key, BaseException):
                raise key
            return key

        monkeypatch.setattr(term.sys.stdin, "isatty", lambda: True, raising=False)
        monkeypatch.setattr(term, "read_key", read)
        out = io.StringIO()
        monkeypatch.setattr(console, "file", out)
        return out
    return feed


@pytest.mark.asyncio
async def test_menu_selection_and_wraparound(keys):
    keys("down", "enter")
    assert await get_ui().ask("Which?", ["a", "b"], allow_custom=False) == "b"
    keys("up", "enter")
    assert await get_ui().pick("Items", [str(i) for i in range(40)]) == "39"
    keys("enter")
    assert await get_ui().pick("Items", ["a", "b", "c"], initial=2) == "c"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["escape", KeyboardInterrupt()])
async def test_cancelling_a_path_approval_denies_it(keys, cancel, tmp_path, monkeypatch):
    manager = PermissionManager()
    manager.allowed_dirs = [str(tmp_path / "allowed")]
    keys(cancel)
    assert await manager.check_and_request_permission("read_file", str(tmp_path / "x.txt")) is False
    assert manager.allowed_dirs == [str(tmp_path / "allowed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", ["escape", KeyboardInterrupt()])
async def test_cancelling_a_guard_approval_denies_it(keys, cancel, mock_engine, monkeypatch):
    guard = SafetyGuard(mock_engine.config_mgr, enabled=True)

    async def risky(*args, **kwargs):
        return {"risk": "high", "verdict": "ask", "reason": "test"}

    monkeypatch.setattr(guard, "assess", risky)
    keys(cancel)
    allowed, assessment = await guard.check("shell", {"command": "x"})
    assert allowed is False and assessment["resolution"] == "user_denied"


@pytest.mark.asyncio
async def test_cancelled_question_is_reported_to_the_model(use_ui):
    use_ui(ScriptedUI(None))
    assert await AskUserTool().execute(question="Go?", options=["Yes"]) == {
        "question": "Go?", "user_response": "", "cancelled": True}


@pytest.mark.asyncio
async def test_brackets_in_questions_and_options_are_shown_literally(keys):
    out = keys("enter")
    answer = await get_ui().ask("Flagged as [high risk]: rm [bold]x [/oops]", ["run [red]it"], allow_custom=False)
    assert answer == "run [red]it"
    shown = out.getvalue().replace("\n", " ")
    assert "[high risk]" in shown and "rm [bold]x [/oops]" in shown and "run [red]it" in shown


@pytest.mark.asyncio
async def test_non_terminal_ui_answers_approvals_and_the_provider_wizard(use_ui, tmp_path):
    manager = PermissionManager()
    manager.allowed_dirs = []
    ui = use_ui(ScriptedUI("Allow Once", "Local", "", "http://localhost:1/v1", "", ""))
    assert await manager.check_and_request_permission("read_file", str(tmp_path / "x")) is True
    assert "read_file" in ui.asked[0][0] and "Deny" in ui.asked[0][1]

    assert await mc._prompt_new_provider() == {
        "key": "local", "name": "Local", "url": "http://localhost:1/v1", "env": "LOCAL_API_KEY", "api": "auto"}

    use_ui(ScriptedUI("local", "Local", ""))   # no URL
    assert await mc._prompt_new_provider() == {}
    use_ui(ScriptedUI("local", None))          # cancelled half way
    assert await mc._prompt_new_provider() == {}


def test_nothing_outside_the_ui_reads_the_keyboard():
    direct = re.compile(r"(?<![\w.])input\(|getch\(|read_key\(|StreamRenderer\(")
    allowed = {"ui", "render", "tests", ".venv"}
    offenders = [
        f"{path.relative_to(ROOT)}:{n}"
        for path in ROOT.rglob("*.py") if path.relative_to(ROOT).parts[0] not in allowed
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if direct.search(line)
    ]
    assert offenders == []
