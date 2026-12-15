"""AcpUI: the UI interface as ACP session/update notifications and permission requests.

- stream()   -> agent_message_chunk (SEARCH/REPLACE blocks left out: edits are
                shown as tool calls with a diff), <think> text -> agent_thought_chunk
- thought()  -> agent_thought_chunk
- say()      -> agent_message_chunk, as plain text; the finished reply, which
                Coder shows again as markdown after streaming it, is not repeated
- confirm()  -> a tool call plus session/request_permission (allow_once / reject_once),
                blocking the worker until the client answers
- tool_start / tool_done -> tool_call / tool_call_update, plan() -> plan

Every call first checks whether the turn was cancelled and, if so, raises
TurnCancelled, which unwinds Coder.send in the worker thread.
"""
import itertools
import json
import re
from contextlib import contextmanager
from typing import List, Optional, Tuple

from rich.markdown import Markdown
from rich.syntax import Syntax

from ..editblock import HEAD_RE, UPDATED_RE
from ..llm import _CONTROL_TOKENS_RE
from ..ui import UI, StatusHandle, plain

ALLOW, REJECT = "allow", "reject"
PERMISSION_OPTIONS = [
    {"optionId": ALLOW, "name": "Allow", "kind": "allow_once"},
    {"optionId": REJECT, "name": "Reject", "kind": "reject_once"},
]
TOOL_KINDS = {"read", "edit", "delete", "move", "search", "execute", "think", "fetch",
              "switch_mode", "other"}


class TurnCancelled(BaseException):
    """The client cancelled the prompt turn. A BaseException, like
    KeyboardInterrupt, so no `except Exception` in Coder swallows it."""


_OPEN_FENCE_RE = re.compile(r"^\s*(```|~~~)[\w+.#-]*\s*$")
_CLOSE_FENCE_RE = re.compile(r"^\s*(```|~~~)\s*$")


def _partial_tag(text: str, tag: str) -> int:
    """Length of the longest end of `text` that could be the start of `tag`."""
    for n in range(min(len(tag) - 1, len(text)), 0, -1):
        if text.endswith(tag[:n]):
            return n
    return 0


class ReplyFilter:
    """Splits the streamed reply into ("message" | "thought", text) pieces.

    <think>...</think> becomes thought. SEARCH/REPLACE blocks are dropped with
    the file name and fence lines in front of them: the client gets each edit
    as a tool call with a diff instead. Prose goes out as it arrives; a line
    that may still turn out to be a block's file name or fence is held back
    until the next line shows what it is."""

    def __init__(self):
        self._raw = ""            # not yet split on think tags
        self._in_think = False
        self._line = ""           # the current line, not yet complete
        self._sent = 0            # how much of _line already went out as prose
        self._held: List[str] = []  # whole lines that may lead into an edit block
        self._in_block = False
        self._after_block = False  # a closing fence may follow

    def feed(self, delta: str) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        self._raw += delta
        while self._raw:
            tag = "</think>" if self._in_think else "<think>"
            i = self._raw.find(tag)
            if i < 0:
                keep = _partial_tag(self._raw, tag)
                piece, self._raw = self._raw[:len(self._raw) - keep], self._raw[len(self._raw) - keep:]
                self._emit(out, piece)
                break
            self._emit(out, self._raw[:i])
            self._raw = self._raw[i + len(tag):]
            self._in_think = not self._in_think
        return out

    def flush(self) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        rest, self._raw = self._raw, ""
        self._emit(out, rest)
        if not self._in_block:
            text = "".join(line + "\n" for line in self._held) + self._line[self._sent:]
            self._message(out, text)
        self.__init__()
        return out

    def _emit(self, out, text: str) -> None:
        if not text:
            return
        if self._in_think:
            out.append(("thought", text))
            return
        self._line += text
        while "\n" in self._line:
            line, self._line = self._line.split("\n", 1)
            sent, self._sent = self._sent, 0
            if sent:
                self._message(out, line[sent:] + "\n")
            else:
                self._whole_line(out, line)
        if self._line and not self._in_block and self._is_prose(self._line):
            self._release(out)
            self._message(out, self._line[self._sent:])
            self._sent = len(self._line)

    def _whole_line(self, out, line: str) -> None:
        if self._in_block:
            if UPDATED_RE.match(line):
                self._in_block, self._after_block = False, True
            return
        if HEAD_RE.match(line):
            self._held = []  # the file name and fence that led into it
            self._in_block = True
            return
        if self._after_block and _CLOSE_FENCE_RE.match(line):
            self._after_block = False
            return
        self._after_block = False
        stripped = line.strip()
        if stripped and (_OPEN_FENCE_RE.match(line) or not re.search(r"\s", stripped)):
            self._held.append(line)
            if len(self._held) > 2:
                self._message(out, self._held.pop(0) + "\n")
            return
        self._release(out)
        self._message(out, line + "\n")

    def _release(self, out) -> None:
        if self._held:
            self._message(out, "".join(line + "\n" for line in self._held))
            self._held = []

    @staticmethod
    def _is_prose(partial: str) -> bool:
        """A partial line that can no longer be a file name, fence or block marker."""
        s = partial.lstrip()
        return bool(s) and s[0] not in "<>=`~" and bool(re.search(r"\s", s))

    @staticmethod
    def _message(out, text: str) -> None:
        text = _CONTROL_TOKENS_RE.sub("", text)
        if text:
            out.append(("message", text))


class AcpUI(UI):
    streams_thoughts = True

    def __init__(self, session):
        self.session = session  # .update(dict), .request_permission(tool_call), .check(), .root
        self._ids = itertools.count(1)
        self.reset()

    def reset(self) -> None:
        """Start a turn clean: a cancelled one may have stopped mid-reply."""
        self._filter = ReplyFilter()
        self._streamed = False   # the model's reply streamed since the last status()
        self._tail = "\n\n"      # end of the message text sent so far
        self._diffs = {}         # edit tool call id -> its diff content

    # ---- sending ----

    def _update(self, update: dict) -> None:
        self.session.check()
        self.session.update(update)

    def _chunk(self, kind: str, text: str) -> None:
        if not text:
            return
        if kind == "message":
            self._tail = (self._tail + text)[-2:]
        self._update({"sessionUpdate": "agent_message_chunk" if kind == "message" else "agent_thought_chunk",
                      "content": {"type": "text", "text": text}})

    def _flush_stream(self) -> None:
        for kind, text in self._filter.flush():
            self._chunk(kind, text)

    def new_id(self, prefix: str = "call") -> str:
        return f"{prefix}_{next(self._ids)}"

    # ---- UI ----

    def say(self, text=None, style: str = "", **terminal) -> None:
        self.session.check()
        if isinstance(text, Syntax):
            return  # an edit block: the client gets the edit as a diff
        if isinstance(text, Markdown) and self._streamed:
            return  # the reply, already streamed
        body = plain(text, terminal.get("markup", True)).strip("\n")
        if not body.strip():
            return
        self._flush_stream()
        lead = "" if self._tail.endswith("\n\n") else ("\n" if self._tail.endswith("\n") else "\n\n")
        self._chunk("message", lead + body + "\n\n")

    @contextmanager
    def status(self, text, timer: bool = False):
        self.session.check()
        self._streamed = False
        yield StatusHandle(lambda _text: self.session.check())
        self._flush_stream()  # not on an exception: a cancelled turn sends nothing more

    def confirm(self, question, default: bool) -> bool:
        self._flush_stream()
        id = self.new_id("ask")
        title = plain(question)
        self._update({"sessionUpdate": "tool_call", "toolCallId": id, "title": title,
                      "kind": "other", "status": "pending"})
        ok = self.ask(id, title)
        self._update({"sessionUpdate": "tool_call_update", "toolCallId": id,
                      "status": "completed" if ok else "failed"})
        return ok

    def stream(self, delta: str) -> None:
        self.session.check()
        self._streamed = True
        for kind, text in self._filter.feed(delta):
            self._chunk(kind, text)

    def thought(self, delta: str) -> None:
        self._chunk("thought", delta)

    def tool_start(self, id: str, title: str, kind: str, detail: str) -> None:
        self._flush_stream()
        try:
            raw = json.loads(detail)
        except (TypeError, ValueError):
            raw = detail
        self._update({"sessionUpdate": "tool_call", "toolCallId": id, "title": title,
                      "kind": kind if kind in TOOL_KINDS else "other",
                      "status": "in_progress", "rawInput": raw})

    def tool_done(self, id: str, status: str, output: str, diff: Optional[List[dict]] = None) -> None:
        content = [self.diff(d["path"], d.get("old_text"), d["new_text"]) for d in diff or []]
        if output:
            content.append({"type": "content", "content": {"type": "text", "text": output}})
        self._update({"sessionUpdate": "tool_call_update", "toolCallId": id,
                      "status": "failed" if status == "failed" else "completed",
                      "content": content})

    def plan(self, entries: List[dict]) -> None:
        self._update({"sessionUpdate": "plan", "entries": [
            {"content": e.get("content", ""), "priority": e.get("priority", "medium"),
             "status": e.get("status", "pending")} for e in entries]})

    # ---- edits (AcpCoder) ----

    def diff(self, rel: str, old: Optional[str], new: str) -> dict:
        return {"type": "diff", "path": str(self.session.root / rel), "oldText": old, "newText": new}

    def edit_start(self, rel: str, old: Optional[str], new: str) -> str:
        """Show an edit as a pending tool call with its diff. Returns its id."""
        self._flush_stream()
        id = self.new_id("edit")
        self._diffs[id] = self.diff(rel, old, new)
        self._update({"sessionUpdate": "tool_call", "toolCallId": id,
                      "title": f"{'Create' if old is None else 'Edit'} {rel}",
                      "kind": "edit", "status": "pending",
                      "content": [self._diffs[id]],
                      "locations": [{"path": str(self.session.root / rel)}]})
        return id

    def edit_end(self, id: str, ok: bool, note: str = "") -> None:
        diff = self._diffs.pop(id, None)
        update = {"sessionUpdate": "tool_call_update", "toolCallId": id,
                  "status": "completed" if ok else "failed"}
        if note:  # content replaces the whole list: keep the diff in it
            update["content"] = ([diff] if diff else []) + [
                {"type": "content", "content": {"type": "text", "text": note}}]
        self._update(update)

    def ask(self, id: str, title: str) -> bool:
        """session/request_permission for tool call `id`: True if allowed."""
        self.session.check()
        outcome = self.session.request_permission({"toolCallId": id, "title": title})
        return outcome.get("outcome") == "selected" and outcome.get("optionId") == ALLOW
