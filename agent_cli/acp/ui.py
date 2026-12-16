"""AcpUI: the UI interface as ACP session/update notifications and permission requests.

- stream()   -> agent_message_chunk (SEARCH/REPLACE blocks left out: edits are
                shown as tool calls with a diff), <think> text -> agent_thought_chunk
- thought()  -> agent_thought_chunk
- say()      -> agent_message_chunk, as plain text; the finished reply, which
                Coder shows again as markdown after streaming it, is not repeated
- confirm()  -> a tool call plus session/request_permission (allow_once / reject_once),
                blocking the worker until the client answers. In agent mode, asked
                while a tool runs: a permission request for that tool call, with
                allow_always too (remembered for the session)
- tool_start / tool_done -> tool_call / tool_call_update, plan() -> plan
- slash commands (AcpCoder): each stage is a tool call (step_begin / step_progress
  / step_end). A review chunk's reply is captured into its tool call instead of
  the message; a documented file's reply is dropped, its diff shown instead.
- agent mode (reset(tool_format)): AgentReplyFilter streams the reply's prose up to
  its first tool call; reply() sends what the filter held back. Tool calls come
  from AcpAgent through tool_begin / tool_diff / tool_output / tool_finish.

Every call first checks whether the turn was cancelled and, if so, raises
TurnCancelled, which unwinds Coder.send in the worker thread.
"""
import itertools
import json
import re
import time
from contextlib import contextmanager
from typing import List, Optional, Tuple

from rich.markdown import Markdown
from rich.syntax import Syntax

from ..editblock import HEAD_RE, UPDATED_RE
from ..llm import _CONTROL_TOKENS_RE
from ..ui import UI, StatusHandle, plain

ALLOW, ALLOW_ALWAYS, REJECT = "allow", "allow_always", "reject"
PERMISSION_OPTIONS = [
    {"optionId": ALLOW, "name": "Allow", "kind": "allow_once"},
    {"optionId": REJECT, "name": "Reject", "kind": "reject_once"},
]


def permission_options(labels: Optional[Tuple[str, str]] = None) -> List[dict]:
    """allow_once / reject_once, named as the question's answers when it has labels."""
    if not labels:
        return PERMISSION_OPTIONS
    return [{"optionId": ALLOW, "name": labels[0], "kind": "allow_once"},
            {"optionId": REJECT, "name": labels[1], "kind": "reject_once"}]


def agent_permission_options(always: str) -> List[dict]:
    """Agent mode's choices. always: what allow_always covers, e.g. "edits"."""
    return [{"optionId": ALLOW, "name": "Allow", "kind": "allow_once"},
            {"optionId": ALLOW_ALWAYS, "name": f"Always allow {always}", "kind": "allow_always"},
            {"optionId": REJECT, "name": "Reject", "kind": "reject_once"}]


def clip(text: str, head: int = 3000, tail: int = 2000) -> str:
    """Long tool output for the client: its first and last part."""
    if len(text) <= head + tail + 200:
        return text
    first = text[:head]
    first = first[:first.rfind("\n") + 1] or first
    last = text[-tail:]
    last = last[last.find("\n") + 1:] or last
    hidden = text[len(first):len(text) - len(last)]
    return f"{first}… {hidden.count(chr(10)) + 1} lines ({len(hidden)} chars) not shown …\n{last}"


def fenced(text: str) -> dict:
    """Tool output as a code block content item."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return {"type": "content", "content": {"type": "text",
                                           "text": f"{fence}\n{text.rstrip(chr(10))}\n{fence}"}}


def text_content(text: str) -> dict:
    return {"type": "content", "content": {"type": "text", "text": text}}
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


# Where a tool call starts in an agent reply, by format. A reply's prose is
# streamed up to the first of these; Agent shows what comes after the calls.
_CALL_TAG = "<tool_call>"
_XML_LINE_RE = re.compile(r"\s*(\{|<function=|```json)")  # bare JSON / function calls
_ACTION_LINE_RE = re.compile(r"\s*(ACTION(\s|$)|<<<)")


class AgentReplyFilter:
    """Splits an agent-mode reply into ("message" | "thought", text) pieces.

    <think>...</think> becomes thought. Prose goes out as it arrives, up to the
    first tool call (<tool_call>, a bare JSON call, an ACTION line); everything
    after it is dropped, and Agent's cleaned reply fills in the rest (see
    AcpUI.reply). A line that may start a call is held until it is whole."""

    def __init__(self, tool_format: str):
        self.action = tool_format == "action"
        self._tags = ["<think>"] if self.action else ["<think>", _CALL_TAG]
        self._raw = ""
        self._in_think = False
        self._stopped = False     # a tool call began: nothing more goes out as prose
        self._line = ""
        self._sent = 0            # how much of _line already went out
        self._fence: Optional[str] = None  # a bare ``` line, held: a JSON call may follow

    def feed(self, delta: str) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        self._raw += delta
        while self._raw and not self._stopped:
            tags = ["</think>"] if self._in_think else self._tags
            found = [(self._raw.find(t), t) for t in tags if t in self._raw]
            if not found:
                keep = max(_partial_tag(self._raw, t) for t in tags)
                piece, self._raw = self._raw[:len(self._raw) - keep], self._raw[len(self._raw) - keep:]
                self._emit(out, piece)
                break
            i, tag = min(found)
            self._emit(out, self._raw[:i])
            self._raw = self._raw[i + len(tag):]
            if tag == _CALL_TAG:
                self._stopped = True  # a held line or fence before it is dropped with it
            else:
                self._in_think = not self._in_think
        return out

    def flush(self) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        rest, self._raw = self._raw, ""
        self._emit(out, rest)
        if not self._stopped and self._line:
            if self._sent:
                ReplyFilter._message(out, self._line[self._sent:])
            else:
                self._whole_line(out, self._line, ended=False)
        if not self._stopped and self._fence is not None:
            ReplyFilter._message(out, self._fence + "\n")
        self.__init__("action" if self.action else "xml")
        return out

    def _starts_call(self, line: str) -> bool:
        return bool((_ACTION_LINE_RE if self.action else _XML_LINE_RE).match(line))

    def _emit(self, out, text: str) -> None:
        if not text or self._stopped:
            return
        if self._in_think:
            out.append(("thought", text))
            return
        self._line += text
        while "\n" in self._line and not self._stopped:
            line, self._line = self._line.split("\n", 1)
            sent, self._sent = self._sent, 0
            if sent:
                ReplyFilter._message(out, line[sent:] + "\n")
            else:
                self._whole_line(out, line)
        if self._stopped or not self._line or self._fence is not None:
            return
        if self._sent or self._is_prose(self._line):
            ReplyFilter._message(out, self._line[self._sent:])
            self._sent = len(self._line)

    def _whole_line(self, out, line: str, ended: bool = True) -> None:
        nl = "\n" if ended else ""
        if self._fence is not None:
            fence, self._fence = self._fence, None
            if not self.action and line.lstrip().startswith("{"):
                self._stopped = True
                return
            ReplyFilter._message(out, fence + "\n")
        if self._starts_call(line):
            self._stopped = True
        elif not self.action and line.strip() == "```" and ended:
            self._fence = line
        else:
            ReplyFilter._message(out, line + nl)

    def _is_prose(self, partial: str) -> bool:
        """A partial line that can no longer start a tool call."""
        s = partial.lstrip()
        if not s:
            return False
        if self.action:
            return not ("ACTION".startswith(s[:6]) or s.startswith("<"))
        return s[0] not in "{<`"


class _ToolCall:
    """The tool call that is running (an agent tool, a Gradle run, a command's
    stage): what confirm() asks about, and where say() notes go."""

    def __init__(self, id: str, title: str, kind: str, always: Optional[Tuple[str, str]]):
        self.id = id
        self.title = title
        self.kind = kind
        self.always = always      # (key remembered by allow_always, its label) or None
        self.diffs: List[dict] = []
        self.locations: List[dict] = []
        self.notes: List[str] = []
        self.declined = False
        # A command stage: what the model's reply does meanwhile. None: it streams
        # as the message; "capture": into this tool call; "drop": not shown.
        self.reply: Optional[str] = None
        self.captured = ""
        self.progress = ""
        self.sent_at = 0.0


class AcpUI(UI):
    streams_thoughts = True

    def __init__(self, session):
        self.session = session  # .update(dict), .request_permission(tool_call), .check(), .root
        self._ids = itertools.count(1)
        self.reset()

    def reset(self, tool_format: Optional[str] = None) -> None:
        """Start a turn clean: a cancelled one may have stopped mid-reply.
        tool_format: an agent-mode turn, whose replies use that format."""
        self.agent_mode = tool_format is not None
        self._filter = AgentReplyFilter(tool_format) if self.agent_mode else ReplyFilter()
        self._reply = ""         # agent mode: the current reply's prose sent so far
        self._tool: Optional[_ToolCall] = None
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

    def _out(self, kind: str, text: str) -> None:
        call = self._tool
        if kind == "message" and call is not None and call.reply is not None:
            if call.reply == "capture":
                call.captured += text
                if time.monotonic() - call.sent_at >= 0.25:
                    self._send_step(call)
            return
        if kind == "message" and self.agent_mode:
            self._reply_chunk(text)
        else:
            self._chunk(kind, text)

    def _reply_chunk(self, text: str) -> None:
        """Agent mode: a piece of the current reply, apart from earlier replies."""
        if not self._reply:
            text = text.lstrip("\n")
            if not text:
                return
            lead = "" if self._tail.endswith("\n\n") else ("\n" if self._tail.endswith("\n") else "\n\n")
            self._chunk("message", lead + text)
        else:
            self._chunk("message", text)
        self._reply += text

    def _flush_stream(self) -> None:
        for kind, text in self._filter.flush():
            self._out(kind, text)

    def new_id(self, prefix: str = "call") -> str:
        return f"{prefix}_{next(self._ids)}"

    # ---- UI ----

    def say(self, text=None, style: str = "", **terminal) -> None:
        self.session.check()
        if self._tool is not None:  # a tool's own remark (a warning before approval)
            note = plain(text, terminal.get("markup", True)).strip()
            if note:
                self._tool.notes.append(note)
            return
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
        if self.agent_mode and self._tool is None:
            self._reply = ""  # a new model reply
        yield StatusHandle(lambda _text: self.session.check())
        self._flush_stream()  # not on an exception: a cancelled turn sends nothing more

    def confirm(self, question, default: bool, labels: Optional[Tuple[str, str]] = None) -> bool:
        if self._tool is not None:
            return self._approve(self._tool)
        self._flush_stream()
        id = self.new_id("ask")
        title = plain(question)
        self._update({"sessionUpdate": "tool_call", "toolCallId": id, "title": title,
                      "kind": "other", "status": "pending"})
        ok = self.ask(id, title, permission_options(labels))
        self._update({"sessionUpdate": "tool_call_update", "toolCallId": id,
                      "status": "completed" if ok else "failed"})
        return ok

    def stream(self, delta: str) -> None:
        self.session.check()
        if self._tool is None or self._tool.reply is None:
            self._streamed = True  # a captured reply is not in the message
        for kind, text in self._filter.feed(delta):
            self._out(kind, text)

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

    # ---- agent mode (AcpAgent, AcpTools) ----

    def reply(self, visible: str) -> None:
        """The reply's text without its tool calls: send what streaming held back."""
        sent, self._reply = self._reply.strip(), self._reply
        if not sent:
            rest = visible
        elif visible.startswith(sent):
            rest = visible[len(sent):]
        else:
            rest = ""  # streamed differently: sending it again would repeat it
        if rest.strip():
            self._reply_chunk(rest)
        self._reply = ""

    def tool_begin(self, id: str, title: str, kind: str, raw_input, locations: List[dict],
                   always: Optional[Tuple[str, str]] = None) -> None:
        """A tool call starts. always: (key, label) when it may ask for permission."""
        self._flush_stream()
        self._tool = _ToolCall(id, title, kind, always)
        self._tool.locations = locations
        update = {"sessionUpdate": "tool_call", "toolCallId": id, "title": title,
                  "kind": kind if kind in TOOL_KINDS else "other",
                  "status": "pending" if always else "in_progress", "rawInput": raw_input}
        if locations:
            update["locations"] = locations
        self._update(update)

    def tool_diff(self, path: str, old: Optional[str], new: str, line: int) -> None:
        """An edit the running tool call is about to make: shown before it is approved."""
        call = self._tool
        if call is None:
            return
        call.diffs.append({"type": "diff", "path": path, "oldText": old, "newText": new})
        if not any(loc["path"] == path for loc in call.locations if "line" in loc):
            call.locations = [loc for loc in call.locations if loc["path"] != path] + [
                {"path": path, "line": line}]
        self._update({"sessionUpdate": "tool_call_update", "toolCallId": call.id,
                      "content": list(call.diffs), "locations": call.locations})

    def tool_output(self, text: str) -> None:
        """Output of a running command, so far."""
        if self._tool is not None:
            self._update({"sessionUpdate": "tool_call_update", "toolCallId": self._tool.id,
                          "status": "in_progress", "content": [fenced(clip(text))]})

    def tool_cancelled(self, text: str) -> None:
        """The running tool call was stopped by session/cancel. Sent although the
        turn is cancelled, so the client sees how it ended."""
        call, self._tool = self._tool, None
        if call is not None:
            content = [fenced(clip(text))] if text.strip() else []
            self.session.update({"sessionUpdate": "tool_call_update", "toolCallId": call.id,
                                 "status": "failed", "content": content + [text_content("Cancelled")]})

    def tool_finish(self, status: str, output: str) -> None:
        call, self._tool = self._tool, None
        if call is None:
            return
        failed = status == "failed" or call.declined
        content = list(call.diffs) + [text_content(n) for n in call.notes]
        if call.declined:
            content.append(text_content("Rejected"))
        elif call.kind in ("edit", "think", "read") and output:
            content.append(text_content(output))
        elif output:
            content.append(fenced(clip(output)))
        update = {"sessionUpdate": "tool_call_update", "toolCallId": call.id,
                  "status": "failed" if failed else "completed", "content": content}
        if call.locations:
            update["locations"] = call.locations
        self._update(update)

    # ---- slash commands (AcpCoder) ----

    def step_begin(self, title: str, kind: str, locations: List[dict]) -> None:
        """A stage of a command, as a tool call. A think stage captures the
        model's reply; an edit stage drops it (its diff is what counts)."""
        self.tool_begin(self.new_id("step"), title, kind, None, locations)
        self._tool.reply = {"think": "capture", "edit": "drop"}.get(kind)

    def step_progress(self, text: str) -> None:
        call = self._tool
        if call is not None:
            call.progress = text
            self._send_step(call)

    def step_end(self, ok: bool = True) -> None:
        call = self._tool
        if call is not None:
            self._flush_stream()
            self.tool_finish("completed" if ok else "failed",
                             call.captured if call.reply == "capture" else call.progress)

    def _send_step(self, call: _ToolCall) -> None:
        text = call.captured if call.reply == "capture" else call.progress
        call.sent_at = time.monotonic()
        self._update({"sessionUpdate": "tool_call_update", "toolCallId": call.id,
                      "content": list(call.diffs) + [text_content(n) for n in call.notes]
                      + ([text_content(text)] if text else [])})

    def running_kind(self) -> Optional[str]:
        """The kind of the running tool call, if any."""
        return self._tool.kind if self._tool is not None else None

    def approve_running(self) -> bool:
        """Ask permission for the running tool call (an edit stage's diff)."""
        return self._tool is not None and self._approve(self._tool)

    def _approve(self, call: _ToolCall) -> bool:
        """confirm() while a tool call runs: may it go ahead?"""
        key, label = call.always or ("", "")
        if key and key in self.session.always:
            return True
        self.session.check()
        ask = {"toolCallId": call.id, "title": call.title, "kind": call.kind, "status": "pending"}
        if call.diffs:
            ask["content"] = list(call.diffs)
        if call.locations:
            ask["locations"] = call.locations
        outcome = self.session.request_permission(
            ask, agent_permission_options(label) if key else PERMISSION_OPTIONS)
        choice = outcome.get("optionId") if outcome.get("outcome") == "selected" else None
        if choice == ALLOW_ALWAYS and key:
            self.session.always.add(key)
        if choice in (ALLOW, ALLOW_ALWAYS):
            self._update({"sessionUpdate": "tool_call_update", "toolCallId": call.id,
                          "status": "in_progress"})
            return True
        call.declined = True
        return False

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

    def ask(self, id: str, title: str, options: Optional[List[dict]] = None) -> bool:
        """session/request_permission for tool call `id`: True if allowed."""
        self.session.check()
        outcome = self.session.request_permission({"toolCallId": id, "title": title}, options)
        return outcome.get("outcome") == "selected" and outcome.get("optionId") == ALLOW
