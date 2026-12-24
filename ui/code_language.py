"""Works out how to highlight a code block from its tag or, without one, its text."""
import json
import re
from typing import Optional

from pygments.lexer import Lexer
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

_ALIASES = {"jsonc": "json5", "jsonl": "json", "ndjson": "json", "env": "ini", "dotenv": "ini",
            "opensees": "tcl", "node": "js", "pwsh": "powershell"}

# For blocks without a tag. Deliberately strict: plain text, logs and ASCII
# drawings must stay uncolored, so a language needs one unmistakable line.
_SIGNS = [(name, re.compile(pattern, re.MULTILINE)) for name, pattern in (
    ("bash", r"\A#!.*\b(?:ba|z|k)?sh\b"),
    ("python", r"\A#!.*\bpython"),
    ("diff", r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@|^diff --git "),
    ("cpp", r"^\s*#\s*include\s*[<\"]|^\s*(?:using namespace \w+;|template\s*<)"),
    ("html", r"\A\s*(?:<!DOCTYPE html|<html\b)"),
    ("xml", r"\A\s*<\?xml\b"),
    ("python", r"^\s*(?:async )?def \w+\(.*\)\s*(?:->.*)?:|^\s*class \w+(?:\(.*\))?:|^from [\w.]+ import \w"
               r"|^import [\w.]+(?: as \w+)?(?:, *[\w.]+)*\s*$|^\s*(?:if|elif|for|while|with) .+:\s*(?:#.*)?$"),
    ("rust", r"^\s*(?:pub )?fn \w+.*[{>]\s*$|^\s*let mut \w"),
    ("go", r"^package \w+\s*$|^func (?:\(.*\) )?\w+\(.*\{\s*$"),
    ("java", r"^\s*public (?:static |final |abstract )*(?:class|interface|void) \w"),
    ("js", r"^\s*(?:export )?(?:const|let|var) [\w{\[].*=|^\s*(?:export )?(?:async )?function\b.*\{|^import .+ from ['\"]"),
    ("sql", r"^\s*(?:SELECT\b.+|INSERT INTO|CREATE (?:TABLE|INDEX|VIEW)|UPDATE \w+ SET|DELETE FROM)"),
    ("powershell", r"^\s*\$\w+ = |^\s*(?:Get|Set|New|Remove|Start|Stop|Write)-[A-Z]\w+"),
    ("bash", r"^\s*(?:\$ )?(?:sudo|git|pip3?|npm|npx|cd|mkdir|curl|docker|apt(?:-get)?|conda|python3?) [\w./~-]"),
)]


def _guess(code: str) -> Optional[str]:
    if code.lstrip()[:1] in ("{", "["):
        try:
            json.loads(code)
            return "json"
        except ValueError:
            pass
    return next((name for name, sign in _SIGNS if sign.search(code)), None)


def find_lexer(code: str, tag: str) -> Optional[Lexer]:
    """The lexer for a block tagged `tag`, or None to leave it plain."""
    # Models also write ```{python}, ```python:src/main.py and ```python,linenos
    name = re.split(r"[\s:,{}]", tag.strip().lstrip("{."), maxsplit=1)[0].lower()
    name = _ALIASES.get(name, name) if name else _guess(code)
    if not name:
        return None
    try:
        return get_lexer_by_name(name, stripnl=False)
    except ClassNotFound:
        return None
