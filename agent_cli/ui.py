"""One interface for everything the user sees and every yes/no question.

Coder, Agent and Tools (and the helpers they call) take a `ui` and never print
or prompt on their own. TerminalUI is today's Rich / prompt_toolkit terminal;
another front end (a web page, an editor) implements UI instead.

Text arguments are Rich markup strings or Rich renderables (Text, Markdown,
Syntax, ...). A UI that is not a terminal can turn them into plain text with
`plain()`. Keyword options of say() (markup, highlight, soft_wrap, end) are
Rich print options: other UIs may ignore them.
"""
import io
import time
from contextlib import contextmanager
from typing import Callable, Iterator, List, Optional, Tuple, Union

from rich.console import Console
from rich.errors import LiveError, MarkupError
from rich.markdown import Markdown
from rich.prompt import Confirm
from rich.syntax import Syntax
from rich.text import Text

from .term import safe_markup


class StatusHandle:
    """What `with ui.status(...) as s` gives: s.update(text) changes the text."""

    def __init__(self, update: Optional[Callable] = None):
        self._update = update

    def update(self, text) -> None:
        if self._update is not None:
            self._update(text)


class UI:
    """Base class: every method must be implemented by a front end."""

    # True: Coder sends thought() the model's thinking piece by piece as it streams.
    # False (the terminal): thinking is not shown, or only as a one-line gist.
    streams_thoughts = False

    def say(self, text=None, style: str = "", **terminal) -> None:
        """Show a message. No text: an empty line."""
        raise NotImplementedError

    def status(self, text, timer: bool = False):
        """Context manager: show `text` as a busy indicator while the block runs.
        Yields a StatusHandle. timer=True adds the elapsed time (long commands)."""
        raise NotImplementedError

    def confirm(self, question, default: bool, labels: Optional[Tuple[str, str]] = None) -> bool:
        """Ask a yes/no question; `default` is the answer to a bare Enter.
        labels: names for the two answers, e.g. ("Accept plan", "Cancel"), where
        the front end shows buttons; the terminal asks y/n."""
        raise NotImplementedError

    def stream(self, delta: str) -> None:
        """A piece of the model's answer as it arrives. In the xml and action tool
        formats it can hold tool-call markup; the finished, cleaned answer still
        comes through say()."""
        raise NotImplementedError

    def thought(self, delta: str) -> None:
        """Plain text of what the model is thinking."""
        raise NotImplementedError

    def tool_start(self, id: str, title: str, kind: str, detail: str) -> None:
        """A tool call begins. kind: read, edit, search, execute, think, fetch or other.
        detail: its arguments as JSON."""
        raise NotImplementedError

    def tool_done(self, id: str, status: str, output: str, diff: Optional[List[dict]] = None) -> None:
        """A tool call ended. status: "completed" or "failed". output: what the
        model gets back. diff: the files it changed, as
        [{"path", "old_text" (None for a new file), "new_text"}]."""
        raise NotImplementedError

    def plan(self, entries: List[dict]) -> None:
        """The task list: [{"content", "status": pending|in_progress|completed}]."""
        raise NotImplementedError


# Tool kind -> color of its line. Reads, searches and fetches are cyan (the default).
KIND_COLORS = {"edit": "yellow", "execute": "magenta", "think": "blue"}


def summarize(name: str, output: str) -> str:
    """One-line gist of a tool result, so the user can follow the agent's
    work instead of watching silent tool calls scroll past."""
    text = output.strip()
    if not text:
        return "(no output)"
    first = text.splitlines()[0].strip()
    lines = text.count("\n") + 1
    if name in ("search", "repo_map", "dependency_graph", "outline"):
        # these already lead with a count/header line
        return first[:160]
    if name == "read_file":
        return f"{lines} lines"
    if name == "list_dir":
        return f"{lines} entr{'y' if lines == 1 else 'ies'}"
    if name in ("write_file", "edit_file", "apply_patch", "todo", "run_command"):
        return first[:160]
    # default: first line, plus a hint if there's more
    return first[:160] + (f" (+{lines - 1} more lines)" if lines > 1 else "")


class _Elapsed:
    """A status label re-rendered on each spinner refresh, so the time ticks."""

    def __init__(self, text):
        self.text = text
        self.start = time.monotonic()

    def set(self, text) -> None:
        self.text = text

    def __rich__(self) -> Text:
        s = int(time.monotonic() - self.start)
        took = f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"
        label = (self.text if isinstance(self.text, Text) else Text.from_markup(self.text)).copy()
        label.append(f" · {took}")
        label.no_wrap, label.overflow = True, "ellipsis"
        return label


class TerminalUI(UI):
    """The terminal: Rich output, Rich/prompt_toolkit yes/no prompts.

    console: the Console to print with, or a function returning it. A function
    is looked up on every call, so a module can keep its own Console (with its
    own emoji / highlight settings) and swap it, as tests do.
    prompt: the Confirm class to ask with, or a function returning it."""

    def __init__(self, console: Union[Console, Callable[[], Console], None] = None,
                 prompt: Optional[Callable] = None):
        self._console = console
        self._prompt = prompt
        self._titles = {}  # tool call id -> title, for the one-line result

    @property
    def console(self) -> Console:
        c = self._console
        if c is None:
            self._console = c = Console()
        return c if isinstance(c, Console) else c()

    @property
    def prompt(self):
        p = self._prompt
        if p is None:
            return Confirm
        return p if isinstance(p, type) else p()

    def say(self, text=None, style: str = "", **terminal) -> None:
        if style:
            terminal["style"] = style
        if text is None:
            self.console.print(**terminal)
        else:
            self.console.print(text, **terminal)

    @contextmanager
    def status(self, text, timer: bool = False) -> Iterator[StatusHandle]:
        if not timer:
            with self.console.status(text) as shown:
                yield StatusHandle(shown.update)
            return
        # A command's spinner: does nothing when another live display is on screen.
        label = _Elapsed(text)
        shown = self.console.status(label, spinner="dots")
        try:
            shown.start()
        except LiveError:
            shown = None
        try:
            yield StatusHandle(label.set)
        finally:
            if shown is not None:
                shown.stop()

    def confirm(self, question, default: bool, labels: Optional[Tuple[str, str]] = None) -> bool:
        return self.prompt.ask(question, default=default)

    def stream(self, delta: str) -> None:
        pass  # the spinner counts the characters; the answer is shown whole, as markdown

    def thought(self, delta: str) -> None:
        self.console.print(f"[dim]\N{THOUGHT BALLOON} {safe_markup(delta)}[/dim]")

    def tool_start(self, id: str, title: str, kind: str, detail: str) -> None:
        self._titles[id] = title
        color = KIND_COLORS.get(kind, "cyan")
        self.console.print(f"[{color}]> {safe_markup(title)}[/{color}] "
                           f"[dim]{safe_markup(detail[:120])}[/dim]")

    def tool_done(self, id: str, status: str, output: str, diff: Optional[List[dict]] = None) -> None:
        title = self._titles.pop(id, "")
        if status == "failed":
            self.console.print(f"[red]{safe_markup(output)}[/red]")
        else:
            self.console.print(f"  [dim]{safe_markup(summarize(title, output))}[/dim]")
        # A diff was shown before the change was approved, so not again here.

    def plan(self, entries: List[dict]) -> None:
        pass  # the todo tool's line already shows the count; the model reads the list


def as_ui(target=None, prompt: Optional[Callable] = None) -> UI:
    """A UI from what older callers pass: a UI, a rich Console, or nothing."""
    if isinstance(target, UI):
        return target
    return TerminalUI(target, prompt)


def plain(text, markup: bool = True) -> str:
    """Plain text of what say() and confirm() get, for UIs that are not a terminal."""
    if text is None:
        return ""
    if isinstance(text, str):
        if not markup:
            return text
        try:
            return Text.from_markup(text).plain
        except MarkupError:
            return text
    if isinstance(text, Text):
        return text.plain
    if isinstance(text, Markdown):
        return text.markup
    if isinstance(text, Syntax):
        return text.code
    out = io.StringIO()
    Console(file=out, width=120, color_system=None, emoji=False).print(text)
    return out.getvalue().rstrip("\n")
