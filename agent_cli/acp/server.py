"""agent-acp: coder as an Agent Client Protocol (v1) agent over stdio.

Editors (Zed, JetBrains IDEs, Android Studio) start it and talk JSON-RPC on
its stdin/stdout. stdout carries only protocol lines: everything else that
would be printed (Rich output, debug prints, child processes) goes to stderr,
which editors show as the agent's log.

AGENT_ACP_LOG=1 appends every message, masked like the model's requests, to
~/.config/agent-cli/acp.log.
"""
import json
import os
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict

from .. import __version__, redact
from .session import Session
from .transport import (INTERNAL_ERROR, INVALID_PARAMS, METHOD_NOT_FOUND, RESOURCE_NOT_FOUND,
                        RpcError, Transport)

PROTOCOL_VERSION = 1
LOG_PATH = Path("~/.config/agent-cli/acp.log")


class AcpServer:
    def __init__(self, transport: Transport):
        self.transport = transport
        self.sessions: Dict[str, Session] = {}
        self.client_fs: dict = {}

    def serve(self) -> None:
        self.transport.serve(self.on_request, self.on_notification)

    # ---- dispatch ----

    def on_request(self, id, method: str, params: dict) -> None:
        handler = {
            "initialize": self.initialize,
            "authenticate": lambda p: {},
            "session/new": self.new_session,
            "session/set_mode": self.set_mode,
            "session/prompt": lambda p: self.session(p).prompt(id, p),
        }.get(method)
        if handler is None:
            self.transport.respond_error(id, RpcError(METHOD_NOT_FOUND, f"Method not found: {method}"))
            return
        try:
            result = handler(params)
        except RpcError as e:
            self.transport.respond_error(id, e)
            return
        except Exception as e:
            print(f"acp: {method} failed: {e!r}", file=sys.stderr)
            self.transport.respond_error(id, RpcError(INTERNAL_ERROR, f"{type(e).__name__}: {e}"))
            return
        if method != "session/prompt":  # the worker answers the prompt when the turn ends
            self.transport.respond(id, result)
        if method == "session/new":  # once the client knows the session
            self.sessions[result["sessionId"]].send_commands()

    def on_notification(self, method: str, params: dict) -> None:
        if method == "session/cancel":
            session = self.sessions.get(params.get("sessionId"))
            if session is not None:
                session.cancel()
        # anything else (extensions, $/...) is ignored, as notifications have no answer

    def session(self, params: dict) -> Session:
        session = self.sessions.get(params.get("sessionId"))
        if session is None:
            raise RpcError(RESOURCE_NOT_FOUND, f"Unknown session {params.get('sessionId')!r}")
        return session

    # ---- methods ----

    def initialize(self, params: dict) -> dict:
        caps = params.get("clientCapabilities") or {}
        fs = caps.get("fs") or {}
        self.client_fs = {"readTextFile": fs.get("readTextFile") is True,
                          "writeTextFile": fs.get("writeTextFile") is True}
        return {
            "protocolVersion": PROTOCOL_VERSION,  # the only one we speak, whatever was asked
            "agentCapabilities": {
                "loadSession": False,
                "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                "mcpCapabilities": {"http": False, "sse": False},
            },
            "agentInfo": {"name": "agent-cli", "title": "agent-cli coder", "version": __version__},
            "authMethods": [],
        }

    def new_session(self, params: dict) -> dict:
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not os.path.isabs(cwd):
            raise RpcError(INVALID_PARAMS, "cwd must be an absolute path")
        if not os.path.isdir(cwd):
            raise RpcError(INVALID_PARAMS, f"cwd {cwd} is not a directory")
        session = Session(self, uuid.uuid4().hex, Path(cwd), dict(self.client_fs))
        self.sessions[session.id] = session
        _log_root[0] = session.root
        return session.new_session_result()

    def set_mode(self, params: dict) -> dict:
        self.session(params).set_mode(params.get("modeId"))
        return {}


# ---- the message log ----

_log_lock = threading.Lock()
_log_root = [Path.cwd()]  # masking rules come from the latest session's project


def _log_enabled() -> bool:
    return os.getenv("AGENT_ACP_LOG", "") not in ("", "0", "false")


def log_message(direction: str, message: dict) -> None:
    line = redact.mask_for_log(_log_root[0], json.dumps(message, ensure_ascii=False))
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    path = LOG_PATH.expanduser()
    with _log_lock:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{stamp} {'<-' if direction == 'in' else '->'} {line}\n")
        except OSError:
            pass


# ---- entry point ----

def _take_stdio():
    """Keep the real stdin/stdout for the protocol and point fds 0/1 elsewhere,
    so nothing else (print, Rich, child processes) can write into the protocol
    stream or read from it."""
    proto_in = os.fdopen(os.dup(0), "rb")
    proto_out = os.fdopen(os.dup(1), "wb")
    sys.stdout.flush()
    os.dup2(2, 1)                        # fd 1 -> stderr, for children too
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)                     # children get no protocol input
    os.close(null)
    sys.stdout = sys.stderr
    sys.stdin = open(os.devnull)
    return proto_in, proto_out


def main() -> None:
    proto_in, proto_out = _take_stdio()
    server = AcpServer(Transport(proto_in, proto_out, log_message if _log_enabled() else None))
    try:
        server.serve()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
