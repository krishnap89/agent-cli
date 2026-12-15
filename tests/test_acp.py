"""agent-acp against a fake ACP client, with the fake model server behind it."""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from agent_cli.acp.ui import ReplyFilter
from tests.acp_client import AcpError, FakeAcpClient
from tests.fake_server import FakeServer

EDIT = """I'll make it greet by name.

hello.py
```python
<<<<<<< SEARCH
def hello():
    print("Hello!")
=======
def hello(name):
    print(f"Hello, {name}!")
>>>>>>> REPLACE
```
Done."""
OLD = 'def hello():\n    print("Hello!")\n'
NEW = 'def hello(name):\n    print(f"Hello, {name}!")\n'


class AcpTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()
        self.root = Path(tmp.name) / "project"
        self.root.mkdir()
        (self.root / "hello.py").write_text(OLD)
        self.server = FakeServer([])
        self.server.start()
        self.addCleanup(self.server.stop)
        self.gate = threading.Event()  # releases a model reply that waits for it
        self.addCleanup(self.gate.set)

    def client(self, script, permission=lambda p: "allow", files=None, **env) -> FakeAcpClient:
        self.server.reset(script)
        base = {"HOME": str(self.home), "AGENT_BASE_URL": self.server.base_url,
                "AGENT_MODEL": "fake-model", "AGENT_MAP": "0", "AGENT_NOTES": "0",
                "AGENT_LINT": "0", "AGENT_INTENT_ROUTING": "0", "AGENT_REDACT": "0"}
        base.update(env)
        client = FakeAcpClient(self.root, base, permission=permission, files=files)
        self.addCleanup(client.close)
        client.initialize()
        return client

    def assert_only_jsonrpc(self, client: FakeAcpClient) -> None:
        self.assertTrue(client.lines)
        for raw in client.lines:
            msg = json.loads(raw)  # fails on anything that isn't one JSON object a line
            self.assertEqual(msg.get("jsonrpc"), "2.0", raw)
            self.assertTrue(raw.endswith(b"\n"))

    def link(self, name="hello.py") -> dict:
        return {"type": "resource_link", "uri": (self.root / name).as_uri(), "name": name}


class InitializeTest(AcpTestCase):
    def test_initialize_and_new_session(self):
        c = self.client([])
        init = c.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        self.assertEqual(init["protocolVersion"], 1)
        self.assertEqual(init["agentInfo"]["name"], "agent-cli")
        self.assertFalse(init["agentCapabilities"]["loadSession"])
        self.assertIn("promptCapabilities", init["agentCapabilities"])
        self.assertEqual(init["authMethods"], [])
        new = c.request("session/new", {"cwd": str(self.root), "mcpServers": []})
        self.assertTrue(new["sessionId"])
        self.assertEqual(new["modes"]["currentModeId"], "code")
        self.assertEqual([m["id"] for m in new["modes"]["availableModes"]], ["ask", "code"])

    def test_a_newer_version_is_answered_with_1(self):
        c = self.client([])
        self.assertEqual(c.request("initialize", {"protocolVersion": 2})["protocolVersion"], 1)

    def test_errors(self):
        c = self.client([])
        with self.assertRaises(AcpError) as e:
            c.request("session/load", {"sessionId": "x"})
        self.assertEqual(e.exception.code, -32601)
        with self.assertRaises(AcpError):
            c.request("session/new", {"cwd": "relative", "mcpServers": []})
        with self.assertRaises(AcpError):
            c.prompt("no-such-session", "hi")
        c.send_raw(b"this is not json\n")
        c.wait_for(lambda: any(b"-32700" in line for line in c.lines))


class PromptTest(AcpTestCase):
    def test_streamed_answer_and_thinking(self):
        c = self.client([{"content": "<think>inline idea</think>Hello there, friend.",
                          "reasoning": "pondering"}])
        sid = c.new_session(self.root)
        self.assertEqual(c.prompt(sid, "hi"), "end_turn")
        self.assertEqual(c.text(), "Hello there, friend.")
        self.assertEqual(c.text("agent_thought_chunk"), "ponderinginline idea")
        self.assertTrue(all(u["sessionId"] == sid for u in c.updates))
        # the model got the prompt, with repo-relative paths only
        self.assertEqual(self.server.requests[0]["messages"][-1]["content"], "hi")

    def test_edit_allowed(self):
        asked = []
        c = self.client([EDIT], permission=lambda p: asked.append(p) or "allow")
        sid = c.new_session(self.root)
        self.assertEqual(c.prompt(sid, "greet by name", self.link()), "end_turn")
        self.assertEqual((self.root / "hello.py").read_text(), NEW)

        call = c.of("tool_call")[-1]
        self.assertEqual(call["kind"], "edit")
        self.assertEqual(call["status"], "pending")
        diff = call["content"][0]
        self.assertEqual(diff, {"type": "diff", "path": str(self.root.resolve() / "hello.py"),
                                "oldText": OLD, "newText": NEW})
        self.assertEqual(call["locations"], [{"path": str(self.root.resolve() / "hello.py")}])
        self.assertEqual(asked[0]["toolCall"]["toolCallId"], call["toolCallId"])
        self.assertEqual([o["kind"] for o in asked[0]["options"]], ["allow_once", "reject_once"])
        done = c.of("tool_call_update")[-1]
        self.assertEqual((done["toolCallId"], done["status"]), (call["toolCallId"], "completed"))
        # the edit block is a diff, not chat text; the prose around it streams
        text = c.text()
        self.assertNotIn("SEARCH", text)
        self.assertNotIn("```", text)
        self.assertIn("I'll make it greet by name.", text)
        self.assertIn("Done.", text)
        # the model sees the file by its repo-relative path
        self.assertIn("hello.py\n```", json.dumps(self.server.requests[0]["messages"])
                      .replace("\\n", "\n"))
        self.assertNotIn(str(self.root.resolve()), json.dumps(self.server.requests[0]["messages"]))

    def test_edit_rejected(self):
        c = self.client([EDIT, "ok"], permission=lambda p: "reject")
        sid = c.new_session(self.root)
        self.assertEqual(c.prompt(sid, "greet by name", self.link()), "end_turn")
        self.assertEqual((self.root / "hello.py").read_text(), OLD)
        done = c.of("tool_call_update")[-1]
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["content"][0]["type"], "diff")  # still shown with its diff
        # the model is told on its next turn
        self.assertEqual(c.prompt(sid, "why?"), "end_turn")
        sent = json.dumps(self.server.requests[-1]["messages"])
        self.assertIn("The user rejected the edit to hello.py", sent)

    def test_new_file_through_client_fs(self):
        files = {str(self.root.resolve() / "hello.py"): OLD + "# unsaved\n"}
        create = "notes.txt\n```\n<<<<<<< SEARCH\n=======\nremember\n>>>>>>> REPLACE\n```\n"
        c = self.client([EDIT.replace('print("Hello!")\n', 'print("Hello!")\n# unsaved\n', 1)
                         .replace('{name}!")\n>>>', '{name}!")\n# unsaved\n>>>'), create],
                        files=files)
        sid = c.new_session(self.root)
        self.assertEqual(c.prompt(sid, "greet", self.link()), "end_turn")
        # read from and written to the editor's buffer, not the disk
        self.assertEqual(files[str(self.root.resolve() / "hello.py")], NEW + "# unsaved\n")
        self.assertEqual((self.root / "hello.py").read_text(), OLD)
        self.assertIn("# unsaved", json.dumps(self.server.requests[0]["messages"]))
        self.assertEqual(c.prompt(sid, "make notes"), "end_turn")
        self.assertEqual(files[str(self.root.resolve() / "notes.txt")], "remember\n")
        self.assertIsNone(c.of("tool_call")[-1]["content"][0]["oldText"])
        writes = [r["params"] for r in c.agent_requests if r["method"] == "fs/write_text_file"]
        self.assertTrue(all(Path(w["path"]).is_absolute() for w in writes))


class CancelTest(AcpTestCase):
    def test_cancel_while_waiting_for_the_model(self):
        c = self.client([lambda m: (self.gate.wait(20), "too late")[1], "second answer"])
        sid = c.new_session(self.root)
        id = c.start("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "slow"}]})
        c.wait_for(lambda: len(self.server.requests) == 1)
        c.notify("session/cancel", {"sessionId": sid})
        self.assertEqual(c.wait(id)["stopReason"], "cancelled")
        self.gate.set()
        self.assertEqual(c.prompt(sid, "again"), "end_turn")
        self.assertEqual(c.text(), "second answer")  # nothing of the cancelled turn
        users = [m["content"] for m in self.server.requests[-1]["messages"] if m["role"] == "user"]
        self.assertNotIn("slow", users)

    def test_cancel_answers_the_pending_permission(self):
        c = self.client([EDIT], permission=lambda p: None)
        sid = c.new_session(self.root)
        id = c.start("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "text", "text": "greet"}, self.link()]})
        c.wait_for(lambda: c.unanswered)
        c.notify("session/cancel", {"sessionId": sid})
        self.assertEqual(c.wait(id)["stopReason"], "cancelled")
        self.assertEqual((self.root / "hello.py").read_text(), OLD)
        # a late answer from the client is ignored
        c._send({"jsonrpc": "2.0", "id": c.unanswered[0]["id"],
                 "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}})
        self.assertEqual(c.request("session/set_mode", {"sessionId": sid, "modeId": "code"}), {})
        self.assertEqual((self.root / "hello.py").read_text(), OLD)


class ModeTest(AcpTestCase):
    def test_switch_to_ask(self):
        c = self.client(["Answer one.", "Answer two."])
        sid = c.new_session(self.root)
        self.assertEqual(c.request("session/set_mode", {"sessionId": sid, "modeId": "ask"}), {})
        c.wait_for(lambda: c.of("current_mode_update"))
        self.assertEqual(c.of("current_mode_update")[-1]["currentModeId"], "ask")
        c.prompt(sid, "what is this?")
        self.assertIn("Answer the user's questions", self.server.requests[-1]["messages"][0]["content"])
        c.request("session/set_mode", {"sessionId": sid, "modeId": "code"})
        c.prompt(sid, "change it")
        self.assertIn("SEARCH/REPLACE", self.server.requests[-1]["messages"][0]["content"])
        with self.assertRaises(AcpError) as e:
            c.request("session/set_mode", {"sessionId": sid, "modeId": "yolo"})
        self.assertEqual(e.exception.code, -32602)


class StdoutTest(AcpTestCase):
    def test_stdout_carries_only_jsonrpc(self):
        # AGENT_DEBUG prints raw replies with print(); the logger writes the log file
        c = self.client([EDIT], AGENT_DEBUG="1", AGENT_ACP_LOG="1")
        sid = c.new_session(self.root)
        self.assertEqual(c.prompt(sid, "greet", self.link()), "end_turn")
        self.assertIn("[stream]", c.stderr_text())  # the noise happened, on stderr
        self.assertEqual(c.close(), 0)
        self.assert_only_jsonrpc(c)
        log = (self.home / ".config" / "agent-cli" / "acp.log").read_text()
        self.assertIn('"method": "session/prompt"', log)
        self.assertIn("-> ", log)
        self.assertIn("<- ", log)


class ReplyFilterTest(unittest.TestCase):
    def run_filter(self, text: str, size: int):
        f, out = ReplyFilter(), []
        for i in range(0, len(text), size):
            out += f.feed(text[i:i + size])
        out += f.flush()
        joined = {"message": "", "thought": ""}
        for kind, piece in out:
            joined[kind] += piece
        return joined

    def test_any_chunking_gives_the_same_text(self):
        reply = "<think>plan it</think>" + EDIT + "\n```python\nprint(1)\n```\nbye"
        for size in (1, 2, 3, 7, 50, 10000):
            got = self.run_filter(reply, size)
            self.assertEqual(got["thought"], "plan it", size)
            self.assertEqual(got["message"], "I'll make it greet by name.\n\nDone.\n"
                             "```python\nprint(1)\n```\nbye", size)

    def test_prose_streams_before_the_line_ends(self):
        f = ReplyFilter()
        self.assertEqual(f.feed("Hello wor"), [("message", "Hello wor")])
        self.assertEqual(f.feed("ld"), [("message", "ld")])
        self.assertEqual(f.feed("\nfoo.py"), [("message", "\n")])  # may be a file name: held
        self.assertEqual(f.flush(), [("message", "foo.py")])


if __name__ == "__main__":
    unittest.main()
