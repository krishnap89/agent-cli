"""One ACP session: a Coder (ask, code) and an Agent (agent) for the session's
cwd, driven by AcpUI.

session/prompt runs Coder.send or Agent.ask in a worker thread, so the protocol keeps being
read while the turn runs (permission answers, file contents, session/cancel).
The model sees repo-relative paths, as in the terminal; the client gets
absolute ones.
"""
import glob
import re
import sys
import threading
import traceback
from pathlib import Path
from typing import List, Optional, Set
from urllib.parse import unquote, urlparse

from ..coder import Coder, Refusal
from ..config import Config
from .. import textfile
from .transport import INTERNAL_ERROR, INVALID_PARAMS, INVALID_REQUEST, Pending, RpcError
from .agent import AcpAgent
from .ui import PERMISSION_OPTIONS, AcpUI, TurnCancelled

MODES = [
    {"id": "ask", "name": "Ask", "description": "Answer questions about the code; no edits"},
    {"id": "code", "name": "Code", "description": "Make changes, asking before each edit"},
    {"id": "agent", "name": "Agent",
     "description": "Work with tools: read, search, run commands and edit, asking before "
                    "commands and edits"},
]
DEFAULT_MODE = "code"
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

    def __init__(self, cfg: Config, mode: str, ui: AcpUI, session: "Session"):
        self.session = session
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


class Session:
    def __init__(self, server, session_id: str, cwd: Path, client_fs: dict):
        self.server = server
        self.id = session_id
        self.root = cwd.resolve()
        self.client_fs = client_fs  # {"readTextFile": bool, "writeTextFile": bool}
        self.mode = DEFAULT_MODE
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
            self.ui.reset(agent.cfg.tool_format if agent else None)
            coder = self.coder
            history = len(coder.history)
            messages = len(agent.messages) if agent else 0
            reason = "end_turn"
            try:
                self.check()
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
                    elif len(coder.history) == history + 1 and coder.history[-1]["role"] == "user":
                        coder.history.pop()
            self._answer(turn, "cancelled" if turn.cancelled.is_set() else reason)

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
