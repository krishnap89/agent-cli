"""JSON-RPC 2.0 over stdio, one JSON object per line: ACP's transport.

Both sides send requests. Incoming requests and notifications go to the
handlers given to serve(); responses to our own requests wake whoever waits
for them in request().
"""
import itertools
import json
import threading
from typing import Any, Callable, Dict, Optional

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
RESOURCE_NOT_FOUND = -32002

LogFn = Optional[Callable[[str, dict], None]]  # (direction "in" | "out", message)


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_json(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return err


class Pending:
    """A request we sent. wait() returns its result or raises RpcError.
    resolve() answers it ourselves (a cancelled permission request): the
    client's answer, if it still comes, is then ignored."""

    def __init__(self, transport: "Transport", id: int):
        self._transport = transport
        self.id = id
        self._done = threading.Event()
        self._result: Any = None
        self._error: Optional[RpcError] = None

    def resolve(self, result: Any = None, error: Optional[RpcError] = None) -> None:
        if self._done.is_set():
            return
        self._transport._forget(self.id)
        self._result, self._error = result, error
        self._done.set()

    def wait(self, timeout: Optional[float] = None) -> Any:
        if not self._done.wait(timeout):
            raise RpcError(INTERNAL_ERROR, "no answer from the client")
        if self._error is not None:
            raise self._error
        return self._result


class Transport:
    def __init__(self, reader, writer, log: LogFn = None):
        self._reader = reader  # binary, line by line
        self._writer = writer  # binary
        self._log = log
        self._write_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending: Dict[int, Pending] = {}
        self._pending_lock = threading.Lock()
        self.closed = threading.Event()

    # ---- sending ----

    def send(self, message: dict) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            if self.closed.is_set():
                return
            try:
                self._writer.write(line.encode("utf-8"))
                self._writer.flush()
            except (OSError, ValueError):  # the client went away
                self.closed.set()
                return
        self._trace("out", message)

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, id, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": id, "result": result})

    def respond_error(self, id, error: RpcError) -> None:
        self.send({"jsonrpc": "2.0", "id": id, "error": error.to_json()})

    def request(self, method: str, params: dict) -> Pending:
        """Send a request; wait() on what this returns for the answer."""
        pending = Pending(self, next(self._ids))
        with self._pending_lock:
            self._pending[pending.id] = pending
        if self.closed.is_set():
            pending.resolve(error=RpcError(INTERNAL_ERROR, "the client is gone"))
        else:
            self.send({"jsonrpc": "2.0", "id": pending.id, "method": method, "params": params})
        return pending

    def _forget(self, id: int) -> None:
        with self._pending_lock:
            self._pending.pop(id, None)

    # ---- receiving ----

    def serve(self, on_request: Callable[[Any, str, dict], None],
              on_notification: Callable[[str, dict], None]) -> None:
        """Read until the client closes stdin. on_request(id, method, params) must
        answer with respond() / respond_error(), now or later from another thread."""
        try:
            for raw in iter(self._reader.readline, b""):
                if raw.strip():
                    self._receive(raw, on_request, on_notification)
        finally:
            self.closed.set()
            with self._pending_lock:
                waiting = list(self._pending.values())
            for p in waiting:
                p.resolve(error=RpcError(INTERNAL_ERROR, "the client is gone"))

    def _receive(self, raw: bytes, on_request, on_notification) -> None:
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            self._trace("in", {"unparsable": raw.decode("utf-8", "replace")})
            self.respond_error(None, RpcError(PARSE_ERROR, f"Parse error: {e}"))
            return
        self._trace("in", msg)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self.respond_error(msg.get("id") if isinstance(msg, dict) else None,
                               RpcError(INVALID_REQUEST, "Invalid request"))
            return
        method = msg.get("method")
        if method is None:  # an answer to one of our requests
            with self._pending_lock:
                pending = self._pending.get(msg.get("id"))
            if pending is not None:
                if "error" in msg:
                    err = msg["error"] or {}
                    pending.resolve(error=RpcError(err.get("code", INTERNAL_ERROR),
                                                   err.get("message", "error"), err.get("data")))
                else:
                    pending.resolve(msg.get("result"))
            return
        params = msg.get("params")
        if params is None:
            params = {}
        if "id" in msg:
            if not isinstance(params, dict):
                self.respond_error(msg["id"], RpcError(INVALID_PARAMS, "params must be an object"))
                return
            on_request(msg["id"], method, params)
        elif isinstance(params, dict):
            on_notification(method, params)

    def _trace(self, direction: str, message: dict) -> None:
        if self._log is not None:
            try:
                self._log(direction, message)
            except Exception:
                pass  # logging must never break the protocol
