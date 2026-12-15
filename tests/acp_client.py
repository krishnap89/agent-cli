"""A fake ACP client: starts agent-acp as a child process and speaks JSON-RPC to it.

It records every stdout line (to check that nothing but protocol gets there),
every session/update, and answers the agent's requests from callbacks:
permission(params) -> "allow" | "reject" | None (None: leave it unanswered),
and an in-memory file system for fs/* when `files` is given.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent


class AcpError(Exception):
    def __init__(self, error: dict):
        super().__init__(error.get("message"))
        self.code = error.get("code")


class FakeAcpClient:
    def __init__(self, cwd: Path, env: Dict[str, str],
                 permission: Callable[[dict], Optional[str]] = lambda p: "allow",
                 files: Optional[Dict[str, str]] = None):
        self.permission = permission
        self.files = files  # absolute path -> text; None: no fs capability
        self.lines: List[bytes] = []        # raw stdout
        self.updates: List[dict] = []       # session/update params, in order
        self.agent_requests: List[dict] = []
        self.unanswered: List[dict] = []    # permission requests left open
        self._results: Dict[int, dict] = {}
        self._cond = threading.Condition()
        self._next = 0
        self._eof = False
        self.stderr = tempfile.TemporaryFile()
        # this checkout first, then what the tests import from (a changed HOME
        # would hide the user's site-packages)
        path = os.pathsep.join([str(REPO)] + [p for p in sys.path if p])
        full_env = dict(os.environ, PYTHONPATH=path, **env)
        # agent-acp, run from this checkout (the installed script may predate it)
        self.proc = subprocess.Popen([sys.executable, "-m", "agent_cli.acp"], cwd=cwd, env=full_env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    # ---- sending ----

    def _send(self, msg: dict) -> None:
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def send_raw(self, data: bytes) -> None:
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def start(self, method: str, params: dict) -> int:
        with self._cond:
            self._next += 1
            id = self._next
        self._send({"jsonrpc": "2.0", "id": id, "method": method, "params": params})
        return id

    def wait(self, id: int, timeout: float = 15) -> dict:
        with self._cond:
            if not self._cond.wait_for(lambda: id in self._results or self._eof, timeout) \
                    or id not in self._results:
                raise TimeoutError(f"no answer to request {id}; stderr:\n{self.stderr_text()}")
            msg = self._results[id]
        if "error" in msg:
            raise AcpError(msg["error"])
        return msg["result"]

    def request(self, method: str, params: dict, timeout: float = 15) -> dict:
        return self.wait(self.start(method, params), timeout)

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self) -> dict:
        fs = {"readTextFile": True, "writeTextFile": True} if self.files is not None else {}
        return self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {"fs": fs},
                                           "clientInfo": {"name": "fake", "version": "0"}})

    def new_session(self, cwd: Path) -> str:
        return self.request("session/new", {"cwd": str(cwd), "mcpServers": []})["sessionId"]

    def prompt(self, sid: str, *blocks, timeout: float = 15) -> str:
        content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
        return self.request("session/prompt", {"sessionId": sid, "prompt": content}, timeout)["stopReason"]

    # ---- receiving ----

    def _read(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            self.lines.append(raw)
            try:
                msg = json.loads(raw)
            except ValueError:
                continue  # the test that reads self.lines reports it
            if "method" not in msg:
                with self._cond:
                    self._results[msg["id"]] = msg
                    self._cond.notify_all()
            elif "id" in msg:
                self._answer(msg)
            else:
                with self._cond:
                    if msg["method"] == "session/update":
                        self.updates.append(msg["params"])
                    self._cond.notify_all()
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def _answer(self, msg: dict) -> None:
        method, params = msg["method"], msg["params"]
        with self._cond:
            self.agent_requests.append(msg)
            self._cond.notify_all()
        if method == "session/request_permission":
            choice = self.permission(params)
            if choice is None:
                with self._cond:
                    self.unanswered.append(msg)
                    self._cond.notify_all()
                return
            result = {"outcome": {"outcome": "selected", "optionId": choice}}
        elif method == "fs/read_text_file" and self.files is not None:
            if params["path"] not in self.files:
                self._send({"jsonrpc": "2.0", "id": msg["id"],
                            "error": {"code": -32002, "message": "not found"}})
                return
            result = {"content": self.files[params["path"]]}
        elif method == "fs/write_text_file" and self.files is not None:
            self.files[params["path"]] = params["content"]
            result = {}
        else:
            self._send({"jsonrpc": "2.0", "id": msg["id"],
                        "error": {"code": -32601, "message": "Method not found"}})
            return
        self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def wait_for(self, predicate: Callable[[], bool], timeout: float = 15) -> None:
        """Wait until predicate() holds. It is checked when the agent sends something
        and every 50 ms, as it may watch something else (the fake model server)."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while not predicate():
                if self._eof:
                    raise EOFError(f"the agent exited; stderr:\n{self.stderr_text()}")
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"condition not met; stderr:\n{self.stderr_text()}")
                self._cond.wait(min(left, 0.05))

    # ---- views ----

    def of(self, kind: str) -> List[dict]:
        return [u["update"] for u in self.updates if u["update"]["sessionUpdate"] == kind]

    def text(self, kind: str = "agent_message_chunk") -> str:
        return "".join(u["content"]["text"] for u in self.of(kind))

    def stderr_text(self) -> str:
        self.stderr.seek(0)
        return self.stderr.read().decode(errors="replace")

    def close(self) -> int:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            code = self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            code = self.proc.wait()
        self._reader.join(timeout=5)
        self.stderr.close()
        return code
