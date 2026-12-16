"""One ACP session: a Coder (ask, code) and an Agent (agent) for the session's
cwd, driven by AcpUI. A prompt starting with a slash command (commands.py) runs
that command on the Coder instead.

session/prompt runs Coder.send or Agent.ask in a worker thread, so the protocol keeps being
read while the turn runs (permission answers, file contents, session/cancel).
The model sees repo-relative paths, as in the terminal; the client gets
absolute ones.
"""
import glob
import os
import re
import subprocess
import sys
import threading
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote, urlparse

from ..coder import Coder, Refusal
from ..config import Config
from .. import textfile
from .transport import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, Pending, RpcError
from . import commands
from .agent import AcpAgent, first_change
from .proc import run_streaming
from .ui import PERMISSION_OPTIONS, AcpUI, TurnCancelled

MODES = [
    {"id": "ask", "name": "Ask", "description": "Answer questions about the code; no edits"},
    {"id": "code", "name": "Code", "description": "Make changes, asking before each edit"},
    {"id": "agent", "name": "Agent",
     "description": "Work with tools: read, search, run commands and edit, asking before "
                    "commands and edits"},
]
DEFAULT_MODE = "code"


def start_mode() -> str:
    """The mode a new session starts in: AGENT_ACP_MODE (ask, code or agent), for
    editors that show no mode picker; code when unset or unknown."""
    value = os.getenv("AGENT_ACP_MODE", "").strip().lower()
    if not value:
        return DEFAULT_MODE
    if value not in {m["id"] for m in MODES}:
        print(f"agent-acp: AGENT_ACP_MODE={value!r} is not ask, code or agent; "
              f"starting in {DEFAULT_MODE}", file=sys.stderr)
        return DEFAULT_MODE
    return value

# After session/cancel, how long to wait for the worker to stop before
# answering the prompt anyway (it may be waiting for the model's first token).
CANCEL_GRACE = 2.0
# Agent.stop_reason -> ACP stopReason
AGENT_STOP = {"max_turns": "max_turn_requests", "max_tokens": "max_tokens"}


class Turn:
    """One session/prompt: its request id, cancel flag and open requests."""

    def __init__(self, request_id):
        self.request_id = request_id
        self.cancelled = threading.Event()
        self.pending: Set[Pending] = set()
        self._answered = False
        self._lock = threading.Lock()

    @property
    def answered(self) -> bool:
        return self._answered

    def answer_once(self) -> bool:
        """True for the first caller: only it may answer the prompt request."""
        with self._lock:
            first, self._answered = not self._answered, True
            return first


class AcpCoder(Coder):
    """Coder whose edits go through the client: each one is a tool call with a
    diff, written only once the user allows it, through the editor's buffers
    when the client offers fs/*."""

    plan_asks_again = True  # each revision of a test plan is asked about again

    def __init__(self, cfg: Config, mode: str, ui: AcpUI, session: "Session"):
        self.session = session
        # A test plan the user did not accept: (target, method, plan). The next
        # prompt, if it is not a command, is taken as changes to it.
        self.pending_plan: Optional[Tuple[str, str, str]] = None
        super().__init__(cfg, mode, ui)

    def _read_text(self, path: Path) -> str:
        text = self.session.read_file(path)
        return super()._read_text(path) if text is None else text

    def _read_for_edit(self, path: Path) -> str:
        why = textfile.problem(path)  # binary or not UTF-8: refused, as in the terminal
        if why:
            raise textfile.NotEditable(why)
        text = self.session.read_file(path)
        return super()._read_for_edit(path) if text is None else re.sub(r"\r\n?", "\n", text)

    def _write_edit(self, rel: str, old: Optional[str], new: str, data: bytes,
                    record) -> Optional[Refusal]:
        ui: AcpUI = self.ui  # type: ignore[assignment]
        if ui.running_kind() == "edit":  # a /doc file: its own tool call shows the diff
            ui.tool_diff(str(self.root / rel), old, new, first_change(old or "", new))
            if not ui.approve_running():
                return Refusal(f"The user rejected the edit to {rel}; it is unchanged.")
            record()
            try:
                if not self.session.write_file(self.root / rel, data.decode("utf-8")):
                    super()._write_edit(rel, old, new, data, lambda: None)
            except (OSError, RpcError) as e:
                ui.say(f"Could not write it: {e}")
                return Refusal(f"Writing {rel} failed: {e}")
            return None
        id = ui.edit_start(rel, old, new)
        if not ui.ask(id, f"{'Create' if old is None else 'Edit'} {rel}"):
            ui.edit_end(id, False, "Rejected")
            return Refusal(f"The user rejected the edit to {rel}; it is unchanged.")
        record()
        try:
            if not self.session.write_file(self.root / rel, data.decode("utf-8")):
                super()._write_edit(rel, old, new, data, lambda: None)
        except (OSError, RpcError) as e:
            ui.edit_end(id, False, f"Could not write it: {e}")
            return Refusal(f"Writing {rel} failed: {e}")
        ui.edit_end(id, True)
        return None

    def _print_usage(self, usage) -> None:
        pass  # token counts are a terminal footer

    # ---- slash commands ----

    def _gradle(self, tasks: List[str], timeout: int) -> Tuple[bool, str]:
        """A Gradle run as an execute tool call, its output streamed; session/cancel kills it."""
        ui: AcpUI = self.ui  # type: ignore[assignment]
        command = "./gradlew " + " ".join(tasks)
        ui.tool_begin(ui.new_id("gradle"), f"Run {command}", "execute",
                      {"command": f"{command} {self.cfg.gradle_args}".strip()}, [])
        try:
            code, out, err = run_streaming([str(self.root / "gradlew")] + tasks + self.cfg.gradle_args.split(),
                                           self.root, timeout, self.session, ui)
        except subprocess.TimeoutExpired:
            output = f"Gradle timed out after {timeout}s"
            ui.tool_finish("failed", output)
            return False, output
        except OSError as e:
            output = f"Could not run ./gradlew: {e}"
            ui.tool_finish("failed", output)
            return False, output
        output = (out + err).strip()
        ui.tool_finish("completed" if code == 0 else "failed", output)
        return code == 0, output

    @contextmanager
    def _step(self, say: str, title: str, kind: str = "think",
              files: Sequence[str] = ()) -> Iterator:
        ui: AcpUI = self.ui  # type: ignore[assignment]
        ui.step_begin(title, kind, [{"path": str(self.root / f)} for f in list(files)[:20]])
        try:
            yield ui.step_progress
        except TurnCancelled:
            raise
        except BaseException:
            ui.step_end(False)
            raise
        ui.step_end(True)

    def _plan_choice(self, target: str, method: str, plan_text: str) -> str:
        ok = self.ui.confirm("Accept this test plan?", default=True, labels=("Accept plan", "Cancel"))
        return "a" if ok else "c"

    def _plan_cancelled(self, target: str, method: str, plan_text: str) -> None:
        self.pending_plan = (target, method, plan_text)
        self.ui.say("Plan not accepted. To change it, send the changes as your next prompt "
                    "(e.g. \"also cover an empty password\"), or attach a source file it should "
                    "read. A slash command, or Ask mode, drops the plan.")


class Session:
    def __init__(self, server, session_id: str, cwd: Path, client_fs: dict):
        self.server = server
        self.id = session_id
        self.root = cwd.resolve()
        self.client_fs = client_fs  # {"readTextFile": bool, "writeTextFile": bool}
        self.mode = start_mode()
        self._local = threading.local()  # .turn: the Turn the current worker runs
        self._turn: Optional[Turn] = None   # the latest turn
        self._turn_lock = threading.Lock()  # one Coder.send at a time
        self.ui = AcpUI(self)
        # Each edit is approved by the user with its diff (request_permission), so
        # Coder's own "edit a file not in the chat?" / "create it?" questions go.
        cfg = Config(workdir=self.root, auto_approve=True)
        self.coder = AcpCoder(cfg, self.mode, self.ui, self)
        self._agent: Optional[AcpAgent] = None  # built on the first agent-mode prompt
        # What allow_always allowed: "edit", "program:<first word>", "command:<command>"
        self.always: Set[str] = set()

    @property
    def agent(self) -> AcpAgent:
        if self._agent is None:
            # Commands and edits are asked about (UI.confirm), so no auto_approve.
            # The tool-call format is AGENT_TOOL_FORMAT, as in the terminal.
            self._agent = AcpAgent(Config(workdir=self.root), self.ui, self)
        return self._agent

    # ---- what AcpUI and AcpCoder call (in the worker) ----

    def _current(self) -> Optional[Turn]:
        return getattr(self._local, "turn", None)

    def cancelled(self) -> bool:
        turn = self._current()
        return turn is not None and turn.cancelled.is_set()

    def check(self) -> None:
        if self.cancelled():
            raise TurnCancelled()

    def update(self, update: dict) -> None:
        self.server.transport.notify("session/update", {"sessionId": self.id, "update": update})

    def _request(self, method: str, params: dict):
        turn = self._current()
        pending = self.server.transport.request(method, dict(params, sessionId=self.id))
        if turn is not None:
            turn.pending.add(pending)
            if turn.cancelled.is_set():  # cancelled while sending
                pending.resolve({"outcome": {"outcome": "cancelled"}})
        try:
            result = pending.wait()
        finally:
            if turn is not None:
                turn.pending.discard(pending)
        self.check()
        return result

    def request_permission(self, tool_call: dict, options: Optional[List[dict]] = None) -> dict:
        result = self._request("session/request_permission",
                               {"toolCall": tool_call, "options": options or PERMISSION_OPTIONS})
        outcome = (result or {}).get("outcome") or {}
        if outcome.get("outcome") == "cancelled":
            raise TurnCancelled()
        return outcome

    def read_file(self, path: Path) -> Optional[str]:
        """The client's view of a file (with unsaved changes), or None: read the disk."""
        if not self.client_fs.get("readTextFile"):
            return None
        try:
            result = self._request("fs/read_text_file", {"path": str(path)})
        except RpcError:
            return None
        content = (result or {}).get("content")
        return content if isinstance(content, str) else None

    def write_file(self, path: Path, text: str) -> bool:
        """Write through the client. False: it can't, write the disk."""
        if not self.client_fs.get("writeTextFile"):
            return False
        self._request("fs/write_text_file", {"path": str(path), "content": text})
        return True

    # ---- protocol methods (in the reader thread) ----

    def new_session_result(self) -> dict:
        return {"sessionId": self.id,
                "modes": {"currentModeId": self.mode, "availableModes": MODES}}

    def set_mode(self, mode_id: str) -> None:
        if mode_id not in {m["id"] for m in MODES}:
            raise RpcError(INVALID_PARAMS, f"unknown mode {mode_id!r}")
        self.mode = mode_id  # a running turn keeps its mode; the next one uses this
        self.update({"sessionUpdate": "current_mode_update", "currentModeId": mode_id})
        self.send_commands()

    def send_commands(self) -> None:
        """available_commands_update: the slash commands of the current mode."""
        self.update({"sessionUpdate": "available_commands_update",
                     "availableCommands": commands.available(self.mode)})

    def prompt(self, request_id, params: dict) -> None:
        blocks = params.get("prompt")
        if not isinstance(blocks, list):
            raise RpcError(INVALID_PARAMS, "prompt must be a list of content blocks")
        busy = self._turn
        if busy is not None and not busy.cancelled.is_set() and not busy.answered:
            raise RpcError(INVALID_REQUEST, "a prompt is already running in this session")
        turn = Turn(request_id)
        self._turn = turn
        threading.Thread(target=self._work, args=(turn, blocks), daemon=True,
                         name=f"acp-turn-{self.id}").start()

    def cancel(self) -> None:
        turn = self._turn
        if turn is None or turn.cancelled.is_set():
            return
        turn.cancelled.set()
        for pending in list(turn.pending):  # unblock the worker
            pending.resolve({"outcome": {"outcome": "cancelled"}})
        timer = threading.Timer(CANCEL_GRACE, self._answer, (turn, "cancelled"))
        timer.daemon = True
        timer.start()

    # ---- the worker ----

    def _work(self, turn: Turn, blocks: List[dict]) -> None:
        with self._turn_lock:  # a cancelled turn may still be winding down
            self._local.turn = turn
            mode = self.mode
            agent = self.agent if mode == "agent" else None
            coder = self.coder
            history = len(coder.history)
            undo_steps = len(coder.undo_stack)
            messages = len(agent.messages) if agent else 0
            command: Optional[Tuple[str, str]] = None
            reason = "end_turn"
            try:
                self.check()
                pending, coder.pending_plan = coder.pending_plan, None
                command = commands.parse(self._first_text(blocks))
                if command is not None:
                    self.ui.reset()
                    self._run_command(command[0], self._command_arg(command[1], blocks), mode, agent)
                elif pending is not None and mode != "ask":
                    self.ui.reset()  # changes to the test plan the user did not accept
                    command = ("test-gen", "")
                    coder.mode = "code"
                    coder.test_gen(pending[0], pending[1],
                                   revise=(pending[2], self._command_arg("", blocks, skip_first=False)))
                    self._share(coder.history[history:], agent)
                else:
                    self.ui.reset(agent.cfg.tool_format if agent else None)
                    text = self._prompt_text(blocks, attach=agent is None)
                    if agent is not None:
                        if text.strip():
                            agent.ask(text)
                        reason = AGENT_STOP.get(agent.stop_reason, reason)
                    else:
                        coder.mode = mode
                        coder.last_finish = ""
                        if text.strip():
                            coder.send(text, mode=mode)
                        if coder.last_finish == "length":
                            reason = "max_tokens"
            except TurnCancelled:
                pass
            except Exception as e:  # report it, keep the session usable
                traceback.print_exc(file=sys.stderr)
                if turn.answer_once():
                    self.server.transport.respond_error(turn.request_id, RpcError(INTERNAL_ERROR, f"{type(e).__name__}: {e}"))
                return
            finally:
                self._local.turn = None
                if turn.cancelled.is_set():
                    # A cancelled request leaves no unanswered question in the history
                    if agent is not None:
                        agent.close_cancelled(messages)
                    if command is not None:
                        self._command_cancelled(command[0], history, undo_steps, agent)
                    elif agent is None and len(coder.history) == history + 1 \
                            and coder.history[-1]["role"] == "user":
                        coder.history.pop()
            self._answer(turn, "cancelled" if turn.cancelled.is_set() else reason)

    def _run_command(self, name: str, arg: str, mode: str, agent: Optional[AcpAgent]) -> None:
        coder = self.coder
        if mode not in commands.BY_NAME[name]["modes"]:
            self.ui.say(f"/{name} works in {commands.where(name)}.")
            return
        coder.mode = "ask" if mode == "ask" else "code"
        coder.offer_reviewed_files = agent is None  # the agent reads files itself
        fix = None
        if agent is not None:
            def fix(errors: str) -> None:
                self.ui.reset(agent.cfg.tool_format)
                agent.ask(f"Fix these compile errors:\n\n{errors}")
        start = len(coder.history)
        commands.run(coder, name, arg, fix)
        self._share(coder.history[start:], agent)

    @staticmethod
    def _share(entries: List[dict], agent: Optional[AcpAgent]) -> None:
        """Agent mode: give the agent what a command left in the Coder's history (a
        review, a report), so "fix 1 and 3" works next. Exchanges that carry
        SEARCH/REPLACE blocks stay out: they teach another edit format."""
        if agent is None:
            return
        i = 0
        while i + 1 < len(entries):
            user, reply = entries[i], entries[i + 1]
            if user["role"] == "user" and reply["role"] == "assistant":
                if "<<<<<<< SEARCH" not in user["content"] + reply["content"]:
                    agent.messages += [dict(user), dict(reply)]
                i += 2
            else:
                i += 1

    def _command_cancelled(self, name: str, history: int, undo_steps: int,
                           agent: Optional[AcpAgent]) -> None:
        """Forget a cancelled command's half-finished exchange. Edits it already
        made stay, and stay on the undo stack; the model is told about them."""
        coder = self.coder
        del coder.history[history:]
        if len(coder.undo_stack) > undo_steps:
            files = sorted({f for step in coder.undo_stack[undo_steps:] for f in step})
            note = [{"role": "user", "content": f"I cancelled /{name}. The edits it had already "
                                                f"made are kept: {', '.join(files)}."},
                    {"role": "assistant", "content": "Ok."}]
            coder.history += note
            if agent is not None:
                agent.messages += [dict(m) for m in note]

    @staticmethod
    def _first_text(blocks: List[dict]) -> str:
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text":
                return b.get("text") or ""
        return ""

    def _command_arg(self, arg: str, blocks: List[dict], skip_first: bool = True) -> str:
        """A command's argument, with the project files the prompt links (for
        /review <files>, /doc <file>) and its other text blocks added.
        skip_first: the first text block is the command line, already in `arg`."""
        parts = [arg] if arg else []
        first = skip_first
        for b in blocks:
            kind = b.get("type") if isinstance(b, dict) else None
            if kind == "text":
                if not first:
                    parts.append(b.get("text") or "")
                first = False
            elif kind in ("resource_link", "resource"):
                uri = b.get("uri", "") if kind == "resource_link" else (b.get("resource") or {}).get("uri", "")
                rel = self._rel(uri)
                if rel:
                    parts.append(rel)
        return " ".join(p.strip() for p in parts if p.strip())

    def _answer(self, turn: Turn, reason: str) -> None:
        if turn.answer_once():
            self.server.transport.respond(turn.request_id, {"stopReason": reason})

    def _prompt_text(self, blocks: List[dict], attach: bool = True) -> str:
        """The prompt as one message. Files it links or embeds that are in the
        project are added to the chat (editable), or with attach=False (agent
        mode, where the model reads files itself) named in it; others are quoted."""
        parts, files = [], []
        for b in blocks:
            kind = b.get("type") if isinstance(b, dict) else None
            if kind == "text":
                parts.append(b.get("text") or "")
            elif kind == "resource_link":
                rel = self._rel(b.get("uri", ""))
                if rel:
                    files.append(rel)
                else:
                    parts.append(f"[{b.get('name') or b.get('uri')}]({b.get('uri')})")
            elif kind == "resource":
                res = b.get("resource") or {}
                rel = self._rel(res.get("uri", ""))
                if rel:
                    files.append(rel)
                elif isinstance(res.get("text"), str):
                    parts.append(f"{res.get('uri', '')}\n```\n{res['text']}\n```")
        if not attach:
            if files:
                parts.append("Files the user attached: " + ", ".join(dict.fromkeys(files)))
            return "\n\n".join(p for p in parts if p)
        new = [f for f in files if f not in self.coder.editable]
        if new:
            self.coder.add([glob.escape(f) for f in new])
        return "\n\n".join(p for p in parts if p)

    def _rel(self, uri: str) -> Optional[str]:
        """Repo-relative path of a file:// URI (or an absolute path) inside the project."""
        if not uri:
            return None
        path = unquote(urlparse(uri).path) if uri.startswith("file:") else uri
        p = Path(path)
        if not p.is_absolute():
            p = self.root / p
        try:
            p = p.resolve()
            return p.relative_to(self.root).as_posix() if p.is_file() else None
        except (ValueError, OSError):
            return None
