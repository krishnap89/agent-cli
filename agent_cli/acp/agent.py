"""Agent mode over ACP: the Agent loop (agent.py) with its tools shown as tool calls.

Each tool the model runs is a tool_call, then tool_call_updates with its status,
diff or output. run_command and every edit ask the user through UI.confirm,
which AcpUI turns into session/request_permission on that tool call. Reads and
writes go through the editor's buffers when the client offers fs/*; commands
stream their output into the tool call and are killed on session/cancel.
"""
import codecs
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import List, Optional, Tuple

from ..agent import Agent
from ..config import Config
from ..term import reveal
from ..tools import Tools
from .ui import AcpUI, TurnCancelled

COMMAND_TIMEOUT = 120  # seconds, as in the terminal
OUTPUT_EVERY = 0.25    # seconds between streamed output updates of a command

# ACP kind of each tool. todo has no tool call: it updates the plan.
KINDS = {
    "read_file": "read", "list_dir": "read", "outline": "read", "repo_map": "read",
    "dependency_graph": "read", "search": "search", "run_command": "execute",
    "write_file": "edit", "edit_file": "edit", "apply_patch": "edit",
    "jira_issue": "fetch", "jira_search": "fetch",
}
EDIT_TOOLS = {"write_file", "edit_file", "apply_patch"}
# Shell syntax that makes a command more than "run this program"
_COMPOUND_RE = re.compile(r"[;&|<>`\n]|\$\(")


def _short(text, limit: int = 100) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def always_key(name: str, args: dict) -> Optional[Tuple[str, str]]:
    """What allow_always remembers for this call, and how the option names it:
    all edits, or a command's program (its first word). A command with shell
    operators (`cd app && rm -rf x`) is remembered only as that exact command,
    so allowing `cd` once never allows whatever follows it. None: never asks."""
    if name in EDIT_TOOLS:
        return "edit", "edits"
    if name != "run_command":
        return None
    command = str(args.get("command", "")).strip()
    if _COMPOUND_RE.search(command):
        return f"command:{command}", "this command"
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    first = words[0] if words else command
    return f"program:{first}", _short(first, 40)


def describe(name: str, args: dict, root: Path) -> Tuple[str, str, List[dict]]:
    """(title, kind, locations) of a tool call, as the client shows it."""
    def path(key: str = "path", default: str = "") -> str:
        return str(args.get(key) or default)

    def where(rel: str, line: Optional[int] = None) -> dict:
        loc = {"path": str((root / rel).resolve()) if rel else str(root)}
        if line:
            loc["line"] = line
        return loc

    kind = KINDS.get(name, "other")
    locations: List[dict] = []
    if name == "read_file":
        start, end = args.get("start_line"), args.get("end_line")
        span = f":{start}-{end}" if start and end else (f":{start}" if start else "")
        title = f"Read {path()}{span}"
        locations = [where(path(), _int(start) or 1)]
    elif name == "list_dir":
        title = f"List {path(default='.')}"
        locations = [where(path())]
    elif name == "outline":
        title = f"Outline {path()}"
        locations = [where(path())]
    elif name == "dependency_graph":
        title = f"Dependencies of {path()}"
        locations = [where(path())]
    elif name == "repo_map":
        title = "Repo map" + (f" '{_short(args['query'], 60)}'" if args.get("query") else "") \
                + (f" in {path()}" if path() else "")
    elif name == "search":
        title = f"Search '{_short(args.get('pattern', ''), 80)}'" \
                + (f" in {path()}" if path() not in ("", ".") else "")
    elif name == "run_command":
        title = f"Run {_short(args.get('command', ''), 120)}"
    elif name in ("write_file", "edit_file"):
        verb = "Edit" if name == "edit_file" or (root / path()).exists() else "Create"
        title = f"{verb} {path()}"
        locations = [where(path())]
    elif name == "apply_patch":
        edits = args.get("edits") if isinstance(args.get("edits"), list) else []
        files = list(dict.fromkeys(str(e.get("path")) for e in edits if isinstance(e, dict)
                                   and e.get("path")))
        title = "Edit " + (", ".join(files[:3]) + (f" +{len(files) - 3} more" if len(files) > 3 else "")
                           if files else "files")
        locations = [where(f) for f in files]
    elif name == "jira_issue":
        title = f"Jira {args.get('key', '')}"
    elif name == "jira_search":
        title = f"Jira search '{_short(args.get('jql', ''), 80)}'"
    else:
        title = name
    return title, kind, locations


def _int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _first_change(old: str, new: str) -> int:
    """1-based line of the first difference, for the client to jump to."""
    a, b = old.split("\n"), new.split("\n")
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i + 1
    return min(len(a), len(b))


class AcpTools(Tools):
    """Tools whose files and commands go through the ACP session."""

    def __init__(self, cfg: Config, ui: AcpUI, session):
        super().__init__(cfg, ui)
        self.session = session

    # Reads see the editor's unsaved text; writes go to its buffers.
    def _read(self, p: Path, errors: str = "strict") -> str:
        text = self.session.read_file(p)
        if text is None:
            return super()._read(p, errors)
        return re.sub(r"\r\n?", "\n", text)

    def _write(self, p: Path, text: str) -> None:
        if not self.session.write_file(p, text):
            super()._write(p, text)

    def _show_diff(self, rel: str, old_text: str, new_text: str) -> bool:
        """The diff goes into the tool call (the client draws it), not into the chat.
        Returns False if an added line has hidden characters, as in the terminal."""
        p = self._resolve(rel)
        self.ui.tool_diff(str(p), old_text if p.exists() else None, new_text,
                          _first_change(old_text, new_text))
        kept = set(self._diff_lines(old_text))
        return all(reveal(line) == line for line in self._diff_lines(new_text) if line not in kept)

    def _shell(self, command: str) -> subprocess.CompletedProcess:
        """Run the command, streaming its output into the tool call. session/cancel
        kills it (and what it started) and ends the turn."""
        proc = subprocess.Popen(command, shell=True, cwd=self.root, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        out: List[str] = []
        err: List[str] = []
        both: List[str] = []  # in arrival order, for the client
        lock = threading.Lock()

        def pump(stream, into: List[str]) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            fd = stream.fileno()
            while True:
                try:
                    data = os.read(fd, 65536)
                except OSError:  # closed under us: the command is over
                    return
                text = decoder.decode(data, final=not data)
                if text:
                    with lock:
                        into.append(text)
                        both.append(text)
                if not data:
                    return

        readers = [threading.Thread(target=pump, args=(proc.stdout, out), daemon=True),
                   threading.Thread(target=pump, args=(proc.stderr, err), daemon=True)]
        for r in readers:
            r.start()
        deadline = time.monotonic() + COMMAND_TIMEOUT
        shown, last = 0, 0.0
        try:
            while proc.poll() is None or any(r.is_alive() for r in readers):
                if self.session.cancelled():
                    _kill(proc)
                    with lock:
                        so_far = "".join(both)
                    self.ui.tool_cancelled(so_far)
                    raise TurnCancelled()
                if time.monotonic() > deadline:
                    _kill(proc)
                    raise subprocess.TimeoutExpired(command, COMMAND_TIMEOUT)
                if proc.poll() is not None:
                    for r in readers:  # a background child may keep the pipes open
                        r.join(timeout=1)
                    break
                now = time.monotonic()
                with lock:
                    count, text = len(both), "".join(both)
                if count != shown and now - last >= OUTPUT_EVERY:
                    self.ui.tool_output(text)
                    shown, last = count, now
                time.sleep(0.05)
        finally:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
        with lock:
            return subprocess.CompletedProcess(command, proc.returncode, "".join(out), "".join(err))


def _kill(proc: subprocess.Popen) -> None:
    """Stop the command and everything it started (its own process group)."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, AttributeError):
        proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            proc.kill()
        proc.wait()


class AcpAgent(Agent):
    """Agent whose tool calls, permissions and replies go to the ACP client."""

    def __init__(self, cfg: Config, ui: AcpUI, session):
        self.session = session
        super().__init__(cfg, chat_only=False, ui=ui)
        self.tools = AcpTools(cfg, ui, session)

    def _show(self, visible: str) -> None:
        self.ui.reply(visible)  # most of it streamed already

    def _print_footer(self, *args, **kwargs) -> None:
        pass  # time and token counts are a terminal footer

    def _exec_tool(self, call: dict) -> str:
        name, args = str(call["name"]), call["arguments"]
        if not isinstance(args, dict):
            args = {}
        ui: AcpUI = self.ui  # type: ignore[assignment]
        self.tools.last_diffs = []
        if name == "todo":  # the client shows the list as the plan
            try:
                output = self.tools.run(name, args)
            except Exception as e:
                return self._error_output(e)
            ui.plan([{"content": t["text"],
                      "status": "completed" if t["status"] == "done" else t["status"]}
                     for t in self.tools.todos])
            return output
        title, kind, locations = describe(name, args, self.tools.root)
        ui.tool_begin(ui.new_id("tool"), title, kind, args, locations, always_key(name, args))
        try:
            output = self.tools.run(name, args)
        except Exception as e:  # goes back to the model; TurnCancelled gets through
            output = self._error_output(e)
            ui.tool_finish("failed", output)
            return output
        ui.tool_finish("completed", output)
        return output

    def close_cancelled(self, start: int) -> None:
        """Leave the history well formed after a cancelled ask() that began with
        `start` messages: no unanswered prompt, no tool call without a result."""
        msgs = self.messages
        if len(msgs) <= start:
            return
        if len(msgs) == start + 1 and msgs[-1]["role"] == "user":
            msgs.pop()  # the model never answered: as if it had not been asked
            return
        note = "Cancelled by the user; nothing more was run."
        last = msgs[-1]
        if last["role"] == "assistant" and last.get("tool_calls"):
            msgs += [{"role": "tool", "tool_call_id": c["id"], "content": note}
                     for c in last["tool_calls"]]
        elif last["role"] == "assistant":
            msgs.append({"role": "user", "content": self._wrap_result(note)})
        elif last["role"] == "tool":
            answered = set()
            for m in reversed(msgs):
                if m["role"] != "tool":
                    asked = m.get("tool_calls") or []
                    msgs += [{"role": "tool", "tool_call_id": c["id"], "content": note}
                             for c in asked if c["id"] not in answered]
                    break
                answered.add(m.get("tool_call_id"))
        msgs.append({"role": "assistant", "content": "(The user cancelled this turn.)"})
