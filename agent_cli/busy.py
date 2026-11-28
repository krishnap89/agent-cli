"""A one-line spinner while a command runs: `⠼ running pytest -q · 12s`."""
import time
from contextlib import contextmanager

from rich.console import Console
from rich.errors import LiveError
from rich.text import Text

from .term import safe_text

console = Console()


class _Label:
    """Re-rendered on each spinner refresh, so the elapsed time ticks."""

    def __init__(self, what: str):
        self.what = what
        self.start = time.monotonic()

    def __rich__(self) -> Text:
        s = int(time.monotonic() - self.start)
        took = f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"
        return Text(f"running {self.what} · {took}", style="dim", no_wrap=True, overflow="ellipsis")


def _short(what: str, limit: int = 60) -> str:
    lines = safe_text(what).strip().splitlines() or [""]
    first = lines[0] + (" …" if len(lines) > 1 else "")
    return first if len(first) <= limit else first[:limit - 1] + "…"


@contextmanager
def running(what: str):
    """Show a spinner with the command and elapsed time until the block ends.
    Does nothing when another live display is already on screen."""
    status = console.status(_Label(_short(what)), spinner="dots")
    try:
        status.start()
    except LiveError:
        status = None
    try:
        yield
    finally:
        if status is not None:
            status.stop()
