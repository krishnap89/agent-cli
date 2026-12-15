"""A small OpenAI-compatible fake server for testing.

Starts an HTTP server on a free port in a background thread.  It answers
POST /v1/chat/completions from a *script* (a list of replies, or a callable
that receives the request messages and returns a reply string).  Every
request is recorded so tests can assert on the messages sent.

Supports both JSON and SSE streaming responses.
"""
import json
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Callable, List, Optional, Union

# A script entry is either a plain string (the assistant reply), a dict with
# "content" and native "tool_calls" ([{"id", "name", "arguments"}]), or a
# callable that receives (messages: list[dict]) and returns either of those.
# A dict may also carry "reasoning": thinking sent apart, as reasoning_content.
ScriptEntry = Union[str, dict, Callable[[List[dict]], Union[str, dict]]]


def _native(reply):
    """(content, OpenAI-style tool_calls or None) of a script reply."""
    if isinstance(reply, dict):
        calls = [{"id": c.get("id", f"call_{i}"), "type": "function",
                  "function": {"name": c["name"], "arguments": c["arguments"]
                               if isinstance(c["arguments"], str) else json.dumps(c["arguments"])}}
                 for i, c in enumerate(reply.get("tool_calls") or [])]
        return reply.get("content") or "", calls or None
    return reply, None


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # silence logs

    def do_POST(self):
        if self.path == "/v1/chat/completions":
            self._handle_chat()
        else:
            self.send_error(404)

    def do_GET(self):
        if self.path == "/v1/models":
            body = json.dumps({"data": [{"id": "fake-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def _handle_chat(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        req = json.loads(raw)
        self.server.requests.append(req)  # type: ignore[attr-defined]

        stream = req.get("stream", False)
        if stream and "stream_options" in req and self.server.reject_stream_options:  # type: ignore[attr-defined]
            self.send_response(400)  # before the script: a refused request uses no reply
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "unknown field stream_options"}')
            return

        script = self.server.script  # type: ignore[attr-defined]
        idx = self.server.call_index  # type: ignore[attr-defined]
        self.server.call_index = idx + 1  # type: ignore[attr-defined]

        if idx < len(script):
            entry = script[idx]
            if callable(entry):
                reply_text = entry(req["messages"])
            else:
                reply_text = entry
        else:
            reply_text = "(no more scripted replies)"

        if stream:
            self._send_stream(reply_text, (req.get("stream_options") or {}).get("include_usage"))
        else:
            self._send_json(reply_text)

    def _send_json(self, text):
        text, calls = _native(text)
        message = {"role": "assistant", "content": text}
        if calls:
            message["tool_calls"] = calls
        body = json.dumps({
            "choices": [{
                "message": message,
                "finish_reason": "tool_calls" if calls else "stop",
            }]
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def _send_stream(self, text, usage: bool = False):
        reasoning = text.get("reasoning") if isinstance(text, dict) else None
        text, calls = _native(text)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if reasoning:
            chunk = json.dumps({"choices": [{"delta": {"reasoning_content": reasoning},
                                             "finish_reason": None}]})
            self.wfile.write(f"data: {chunk}\n\n".encode())
        for i, c in enumerate(calls or []):  # as OpenAI does: id and name, then arguments
            first = {"index": i, "id": c["id"], "type": "function",
                     "function": {"name": c["function"]["name"], "arguments": ""}}
            rest = {"index": i, "function": {"arguments": c["function"]["arguments"]}}
            for delta in (first, rest):
                chunk = json.dumps({"choices": [{"delta": {"tool_calls": [delta]},
                                                 "finish_reason": None}]})
                self.wfile.write(f"data: {chunk}\n\n".encode())
        # Send the whole text as one chunk for simplicity
        chunk = json.dumps({
            "choices": [{
                "delta": {"content": text},
                "finish_reason": None,
            }]
        })
        self.wfile.write(f"data: {chunk}\n\n".encode())
        # finish chunk
        done_chunk = json.dumps({
            "choices": [{
                "delta": {},
                "finish_reason": "tool_calls" if calls else "stop",
            }]
        })
        self.wfile.write(f"data: {done_chunk}\n\n".encode())
        if usage:  # as OpenAI sends it: a last chunk with no choices
            usage_chunk = json.dumps({"choices": [], "usage": {
                "prompt_tokens": 1200, "completion_tokens": 30, "total_tokens": 1230,
                "prompt_tokens_details": {"cached_tokens": 1000}}})
            self.wfile.write(f"data: {usage_chunk}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


class FakeServer:
    """Usage::

        server = FakeServer(["reply 1", "reply 2"])
        server.start()
        # ... run tests using server.base_url ...
        server.stop()

    Or as a context manager::

        with FakeServer(["reply"]) as srv:
            cfg = Config(base_url=srv.base_url, ...)
    """

    def __init__(self, script: Optional[List[ScriptEntry]] = None,
                 reject_stream_options: bool = False):
        self.script = script or []
        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        # Answer 400 to stream_options, like an older server.
        self.httpd.reject_stream_options = reject_stream_options  # type: ignore[attr-defined]
        self.httpd.script = self.script  # type: ignore[attr-defined]
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.httpd.call_index = 0  # type: ignore[attr-defined]
        self._thread = None  # type: Optional[threading.Thread]

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/v1"

    @property
    def requests(self) -> list:
        return self.httpd.requests  # type: ignore[attr-defined]

    def reset(self, script: Optional[List[ScriptEntry]] = None):
        """Reset for reuse: clear requests, reset index, optionally set a new script."""
        self.httpd.requests = []  # type: ignore[attr-defined]
        self.httpd.call_index = 0  # type: ignore[attr-defined]
        if script is not None:
            self.script = script
            self.httpd.script = script  # type: ignore[attr-defined]

    def start(self):
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        self.httpd.shutdown()
        if self._thread:
            self._thread.join(timeout=5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
