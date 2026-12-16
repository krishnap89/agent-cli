"""Slash commands over ACP: /review, /test-gen, /doc and /compile.

Advertised with available_commands_update after session/new and every mode
change. A prompt whose text starts with "/<name>" of one of them runs it (the
Coder methods the terminal uses) in the worker thread instead of a chat turn;
any other /word goes to the model as text.
"""
import re
from typing import Callable, Dict, List, Optional, Tuple

ALL_MODES = ("ask", "code", "agent")
EDIT_MODES = ("code", "agent")  # the commands that change files or run Gradle

COMMANDS: List[dict] = [
    {"name": "review", "modes": ALL_MODES,
     "description": "Review changes with the model: findings by severity, with line numbers",
     "hint": "uncommitted changes, staged, <branch>, A..B, or files"},
    {"name": "test-gen", "modes": EDIT_MODES,
     "description": "Write JVM unit tests for a Kotlin class, then compile and run them",
     "hint": "<Class> [method]"},
    {"name": "doc", "modes": EDIT_MODES,
     "description": "Write KDoc / Javadoc for declarations that have none (--update: refresh stale ones)",
     "hint": "<class, file or folder>"},
    {"name": "compile", "modes": EDIT_MODES,
     "description": "Compile with Gradle: the modules of the files in the chat, or all of them",
     "hint": "[all]"},
]
BY_NAME: Dict[str, dict] = {c["name"]: c for c in COMMANDS}
_MODE_NAMES = {"ask": "Ask", "code": "Code", "agent": "Agent"}


def available(mode: str) -> List[dict]:
    """The commands of a mode, as ACP AvailableCommand objects."""
    return [{"name": c["name"], "description": c["description"], "input": {"hint": c["hint"]}}
            for c in COMMANDS if mode in c["modes"]]


def parse(text: str) -> Optional[Tuple[str, str]]:
    """("test-gen", "LoginViewModel login") for "/test-gen LoginViewModel login";
    None when the text doesn't start with one of the commands."""
    m = re.match(r"\s*/([\w-]+)(?:[ \t]+|$|(?=\n))(.*)", text, re.DOTALL)
    if not m or m.group(1) not in BY_NAME:
        return None
    return m.group(1), m.group(2).strip()


def where(name: str) -> str:
    """'Code and Agent modes': where a command can run."""
    modes = [_MODE_NAMES[m] for m in BY_NAME[name]["modes"]]
    return (", ".join(modes[:-1]) + " and " + modes[-1] if len(modes) > 1 else modes[0]) + " modes"


def run(coder, name: str, arg: str, fix: Optional[Callable[[str], None]] = None) -> None:
    """Run one command with `coder` (an AcpCoder). fix: what /compile's
    "Ask the model to fix them?" does (None: a code-mode request)."""
    say = coder.ui.say
    if name == "review":
        coder.review(arg)
    elif name == "test-gen":
        words = arg.split()
        if not words:
            say("[yellow]Usage: /test-gen <class|file> \\[method][/yellow]")
        else:
            coder.test_gen(words[0], words[1] if len(words) > 1 else "")
    elif name == "doc":
        update = "--update" in arg.split()
        target = " ".join(w for w in arg.split() if w != "--update")
        if not target:
            say("[yellow]Usage: /doc <class|file|folder> [--update][/yellow]")
        else:
            coder.doc_gen(target, update_mode=update)
    elif name == "compile":
        coder.compile(arg, fix)
