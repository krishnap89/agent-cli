"""A one-line spinner while a command runs: `⠼ running pytest -q · 12s`."""
from contextlib import contextmanager
from typing import Optional

from rich.console import Console
from rich.text import Text

from .term import safe_text
from .ui import UI, TerminalUI

console = Console()
_ui = TerminalUI(lambda: console)


def _short(what: str, limit: int = 60) -> str:
    lines = safe_text(what).strip().splitlines() or [""]
    first = lines[0] + (" …" if len(lines) > 1 else "")
    return first if len(first) <= limit else first[:limit - 1] + "…"


@contextmanager
def running(what: str, ui: Optional[UI] = None):
    """Show a spinner with the command and elapsed time until the block ends.
    Does nothing when another live display is already on screen."""
    with (ui or _ui).status(Text(f"running {_short(what)}", style="dim"), timer=True):
        yield
