"""agent-acp against a fake ACP client, with the fake model server behind it."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_cli.acp.ui import AgentReplyFilter, ReplyFilter, clip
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
        self.assertEqual([m["id"] for m in new["modes"]["availableModes"]], ["ask", "code", "agent"])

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


def call(name: str, **args) -> str:
    """A tool call in the xml format."""
    return "<tool_call>\n" + json.dumps({"name": name, "arguments": args}) + "\n</tool_call>"


class AgentModeTest(AcpTestCase):
    def agent(self, script, permission=lambda p: "allow", files=None, **env):
        c = self.client(script, permission=permission, files=files,
                        **dict({"AGENT_TOOL_FORMAT": "xml"}, **env))
        sid = c.new_session(self.root)
        self.assertEqual(c.request("session/set_mode", {"sessionId": sid, "modeId": "agent"}), {})
        return c, sid

    def path(self, name="hello.py") -> str:
        return str(self.root.resolve() / name)

    @staticmethod
    def permissions(c):
        return [r["params"] for r in c.agent_requests if r["method"] == "session/request_permission"]

    @staticmethod
    def final(c, call_id):
        return [u for u in c.of("tool_call_update") if u["toolCallId"] == call_id][-1]

    @staticmethod
    def shown(update) -> str:
        return "".join(item["content"]["text"] for item in update.get("content") or []
                       if item["type"] == "content")

    def test_read_through_the_editor(self):
        files = {self.path(): OLD + "# unsaved\n"}
        c, sid = self.agent([{"content": "<think>look first</think>Let me look.\n"
                                         + call("read_file", path="hello.py", start_line=1, end_line=3),
                              "reasoning": "plan"},
                             "It prints Hello."], files=files)
        self.assertEqual(c.prompt(sid, "what does hello do?"), "end_turn")
        tool = c.of("tool_call")[0]
        self.assertEqual((tool["kind"], tool["title"], tool["status"]),
                         ("read", "Read hello.py:1-3", "in_progress"))
        self.assertEqual(tool["locations"], [{"path": self.path(), "line": 1}])
        done = self.final(c, tool["toolCallId"])
        self.assertEqual(done["status"], "completed")
        self.assertIn("# unsaved", self.shown(done))  # the editor's text, not the disk's
        self.assertIn("# unsaved", json.dumps(self.server.requests[1]["messages"]))
        self.assertFalse(self.permissions(c))  # reads never ask
        # prose streams, the call markup does not; thinking goes apart
        text = c.text()
        self.assertNotIn("tool_call", text)
        self.assertNotIn("read_file", text)
        self.assertEqual(text, "Let me look.\n\nIt prints Hello.")
        self.assertEqual(c.text("agent_thought_chunk"), "planlook first")
        # the agent loop, with the xml format's system prompt
        self.assertIn("<tool_call>", self.server.requests[0]["messages"][0]["content"])

    def test_search(self):
        c, sid = self.agent([call("search", pattern="def hello"), "Found it."])
        self.assertEqual(c.prompt(sid, "where is hello?"), "end_turn")
        tool = c.of("tool_call")[0]
        self.assertEqual((tool["kind"], tool["title"]), ("search", "Search 'def hello'"))
        done = self.final(c, tool["toolCallId"])
        self.assertEqual(done["status"], "completed")
        self.assertIn("hello.py", self.shown(done))
        self.assertFalse(self.permissions(c))

    def test_command_allowed(self):
        c, sid = self.agent([call("run_command", command="echo hi"), "It printed hi."])
        self.assertEqual(c.prompt(sid, "say hi"), "end_turn")
        tool = c.of("tool_call")[0]
        self.assertEqual((tool["kind"], tool["title"], tool["status"]),
                         ("execute", "Run echo hi", "pending"))
        [asked] = self.permissions(c)
        self.assertEqual(asked["toolCall"]["toolCallId"], tool["toolCallId"])
        self.assertEqual([o["kind"] for o in asked["options"]],
                         ["allow_once", "allow_always", "reject_once"])
        self.assertIn("echo", [o["name"] for o in asked["options"]][1])
        done = self.final(c, tool["toolCallId"])
        self.assertEqual(done["status"], "completed")
        self.assertIn("hi", self.shown(done))
        self.assertIn("exit code: 0", json.dumps(self.server.requests[1]["messages"]))

    def test_command_rejected(self):
        marker = self.root / "ran"
        c, sid = self.agent([call("run_command", command=f"touch {marker}"), "Okay, I won't."],
                            permission=lambda p: "reject")
        self.assertEqual(c.prompt(sid, "touch it"), "end_turn")
        self.assertFalse(marker.exists())
        tool = c.of("tool_call")[0]
        done = self.final(c, tool["toolCallId"])
        self.assertEqual(done["status"], "failed")
        self.assertIn("Rejected", self.shown(done))
        # the model is told, and the loop goes on to its answer
        self.assertIn("User denied the command.", json.dumps(self.server.requests[1]["messages"]))
        self.assertEqual(c.text(), "Okay, I won't.")

    def test_command_allow_always_is_per_program(self):
        answers = ["allow_always", "allow"]
        c, sid = self.agent([call("run_command", command="echo one"),
                             call("run_command", command="echo two"),
                             call("run_command", command="ls"),
                             call("run_command", command="echo three && echo four"),
                             "done"],
                            permission=lambda p: answers.pop(0) if answers else "allow")
        self.assertEqual(c.prompt(sid, "go"), "end_turn")
        asked = [p["toolCall"]["title"] for p in self.permissions(c)]
        # echo two runs without asking; ls is another program; a compound command
        # is never covered by allowing its first word
        self.assertEqual(asked, ["Run echo one", "Run ls", "Run echo three && echo four"])
        self.assertEqual([u["status"] for u in c.of("tool_call_update") if u.get("content")][-4:],
                         ["completed"] * 4)
        # remembered for the session: the next prompt does not ask either
        self.server.reset([call("run_command", command="echo five"), "ok"])
        self.assertEqual(c.prompt(sid, "again"), "end_turn")
        self.assertEqual(len(self.permissions(c)), 3)

    def test_edit_with_diff_and_allow_always(self):
        new = OLD.replace('"Hello!"', '"Hi!"')
        asked = []
        c, sid = self.agent([call("edit_file", path="hello.py", old_str='print("Hello!")',
                                  new_str='print("Hi!")'),
                             call("write_file", path="notes.txt", content="remember\n"),
                             "Edited."],
                            permission=lambda p: asked.append(p) or "allow_always")
        self.assertEqual(c.prompt(sid, "say hi instead"), "end_turn")
        self.assertEqual((self.root / "hello.py").read_text(), new)
        self.assertEqual((self.root / "notes.txt").read_text(), "remember\n")
        edit, create = c.of("tool_call")
        self.assertEqual((edit["kind"], edit["title"], edit["status"]), ("edit", "Edit hello.py", "pending"))
        self.assertEqual(create["title"], "Create notes.txt")
        diff = {"type": "diff", "path": self.path(), "oldText": OLD, "newText": new}
        # the diff and the changed line are shown before the user is asked
        shown = [u for u in c.of("tool_call_update") if u["toolCallId"] == edit["toolCallId"]][0]
        self.assertEqual(shown["content"], [diff])
        self.assertEqual(shown["locations"], [{"path": self.path(), "line": 2}])
        self.assertEqual(asked[0]["toolCall"]["content"], [diff])
        self.assertEqual(len(asked), 1)  # "all edits" covers the new file
        done = self.final(c, edit["toolCallId"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["content"][0], diff)
        self.assertIsNone(self.final(c, create["toolCallId"])["content"][0]["oldText"])

    def test_edit_rejected_and_through_the_editor(self):
        files = {self.path(): OLD}
        c, sid = self.agent([call("edit_file", path="hello.py", old_str="Hello", new_str="Bye"),
                             call("edit_file", path="hello.py", old_str="Hello", new_str="Hey"),
                             "ok"], files=files,
                            permission=lambda p: "reject" if "Bye" in json.dumps(p) else "allow")
        self.assertEqual(c.prompt(sid, "change it"), "end_turn")
        self.assertEqual(files[self.path()], OLD.replace("Hello", "Hey"))  # the editor's buffer
        self.assertEqual((self.root / "hello.py").read_text(), OLD)       # not the disk
        first, second = c.of("tool_call")
        self.assertEqual(self.final(c, first["toolCallId"])["status"], "failed")
        self.assertEqual(self.final(c, second["toolCallId"])["status"], "completed")
        self.assertIn("User denied the edit.", json.dumps(self.server.requests[1]["messages"]))

    def test_cancel_while_a_command_runs(self):
        pid_file = self.root / "pid"
        c, sid = self.agent([call("run_command", command=f"echo $$ > {pid_file}; echo started; sleep 30"),
                             "never", "After the cancel."])
        id = c.start("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "wait"}]})
        # the output streams into the tool call while the command runs
        c.wait_for(lambda: any("started" in self.shown(u) for u in c.of("tool_call_update")))
        began = time.monotonic()
        c.notify("session/cancel", {"sessionId": sid})
        self.assertEqual(c.wait(id)["stopReason"], "cancelled")
        self.assertLess(time.monotonic() - began, 5)
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            self.fail("the command is still running")
        tool = c.of("tool_call")[0]
        self.assertEqual(self.final(c, tool["toolCallId"])["status"], "failed")
        self.assertEqual(len(self.server.requests), 1)  # the loop stopped
        # the session goes on, and the model learns the call was cancelled
        self.server.reset(["After the cancel."])
        self.assertEqual(c.prompt(sid, "and now?"), "end_turn")
        sent = json.dumps(self.server.requests[0]["messages"])
        self.assertIn("Cancelled by the user", sent)

    def test_action_and_native_formats(self):
        for fmt, first in (("action", "Listing.\nACTION list_dir path=.\n"),
                           ("native", {"content": "Listing.", "tool_calls": [
                               {"id": "c1", "name": "list_dir", "arguments": {}}]})):
            with self.subTest(fmt):
                c, sid = self.agent([first, "Two files."], AGENT_TOOL_FORMAT=fmt)
                self.assertEqual(c.prompt(sid, "list"), "end_turn")
                tool = c.of("tool_call")[0]
                self.assertEqual(self.final(c, tool["toolCallId"])["status"], "completed")
                self.assertEqual(c.text(), "Listing.\n\nTwo files.")
                if fmt == "native":
                    self.assertTrue(self.server.requests[0].get("tools"))
                    self.assertEqual(self.server.requests[1]["messages"][-1]["role"], "tool")

    def test_max_turns(self):
        c, sid = self.agent([call("list_dir")] * 3, AGENT_MAX_TURNS="2")
        self.assertEqual(c.prompt(sid, "loop"), "max_turn_requests")
        self.assertEqual(len(self.server.requests), 2)

    def test_todo_is_the_plan(self):
        c, sid = self.agent([call("todo", action="set", items=[
            {"text": "read", "status": "in_progress"}, {"text": "fix"}]), "Planned."])
        self.assertEqual(c.prompt(sid, "plan it"), "end_turn")
        self.assertEqual(c.of("plan")[-1]["entries"], [
            {"content": "read", "priority": "medium", "status": "in_progress"},
            {"content": "fix", "priority": "medium", "status": "pending"}])
        self.assertFalse(c.of("tool_call"))

    def test_mode_switch_mid_session(self):
        c = self.client(["Code answer.", call("list_dir"), "Agent answer.", "Ask answer."],
                        AGENT_TOOL_FORMAT="xml")
        sid = c.new_session(self.root)
        self.assertEqual(c.prompt(sid, "hi"), "end_turn")
        self.assertIn("SEARCH/REPLACE", self.server.requests[0]["messages"][0]["content"])
        c.request("session/set_mode", {"sessionId": sid, "modeId": "agent"})
        c.wait_for(lambda: c.of("current_mode_update"))
        self.assertEqual(c.of("current_mode_update")[-1]["currentModeId"], "agent")
        self.assertEqual(c.prompt(sid, "list files"), "end_turn")
        self.assertIn("run_command", self.server.requests[1]["messages"][0]["content"])
        self.assertEqual(c.of("tool_call")[-1]["title"], "List .")
        self.assertIn("hello.py", self.shown(c.of("tool_call_update")[-1]))
        c.request("session/set_mode", {"sessionId": sid, "modeId": "ask"})
        self.assertEqual(c.prompt(sid, "and now?"), "end_turn")
        self.assertIn("Answer the user's questions", self.server.requests[-1]["messages"][0]["content"])
        self.assertEqual(c.text(), "Code answer.Agent answer.Ask answer.")  # one per turn

    def test_starting_mode_from_env(self):
        c = self.client([call("list_dir"), "Agent answer."], AGENT_TOOL_FORMAT="xml",
                        AGENT_ACP_MODE="Agent")
        new = c.request("session/new", {"cwd": str(self.root), "mcpServers": []})
        self.assertEqual(new["modes"]["currentModeId"], "agent")
        c.wait_for(lambda: c.of("available_commands_update"))
        names = [x["name"] for x in c.of("available_commands_update")[-1]["availableCommands"]]
        self.assertIn("compile", names)  # agent-mode commands
        self.assertEqual(c.prompt(new["sessionId"], "list files"), "end_turn")
        self.assertIn("run_command", self.server.requests[0]["messages"][0]["content"])
        self.assertEqual(c.of("tool_call")[-1]["title"], "List .")
        c.request("session/set_mode", {"sessionId": new["sessionId"], "modeId": "code"})
        self.assertEqual(c.of("current_mode_update")[-1]["currentModeId"], "code")

    def test_unknown_starting_mode_falls_back_to_code(self):
        c = self.client([], AGENT_ACP_MODE="turbo")
        new = c.request("session/new", {"cwd": str(self.root), "mcpServers": []})
        self.assertEqual(new["modes"]["currentModeId"], "code")


class AgentReplyFilterTest(unittest.TestCase):
    def run_filter(self, fmt: str, text: str, size: int):
        f, out = AgentReplyFilter(fmt), []
        for i in range(0, len(text), size):
            out += f.feed(text[i:i + size])
        out += f.flush()
        joined = {"message": "", "thought": ""}
        for kind, piece in out:
            joined[kind] += piece
        return joined

    def check(self, fmt: str, reply: str, message: str, thought: str = ""):
        for size in (1, 2, 3, 7, 50, 10000):
            got = self.run_filter(fmt, reply, size)
            self.assertEqual(got["message"], message, (fmt, size))
            self.assertEqual(got["thought"], thought, (fmt, size))

    def test_xml_stops_at_the_call(self):
        self.check("xml", "<think>hm</think>I'll read it.\n" + call("read_file", path="a") + "\nafter",
                   "I'll read it.\n", "hm")
        self.check("xml", "Reading.<tool_call>{}</tool_call>", "Reading.")
        self.check("xml", "Bare call:\n{\"name\": \"list_dir\", \"arguments\": {}}", "Bare call:\n")
        self.check("xml", "Fenced:\n```\n{\"name\": \"x\"}\n```", "Fenced:\n")
        self.check("xml", "Code:\n```\nprint(1)\n```\nbye", "Code:\n```\nprint(1)\n```\nbye")
        self.check("native", "Just prose, a < b.", "Just prose, a < b.")

    def test_action_stops_at_the_action_line(self):
        self.check("action", "Let me look.\nACTION read_file path=a.py\n", "Let me look.\n")
        self.check("action", "ACTIONS speak louder.\nAlso this.", "ACTIONS speak louder.\nAlso this.")
        self.check("action", "Write:\nACTION write_file path=x\n<<<CONTENT\nhi\nCONTENT>>>\n",
                   "Write:\n")

    def test_clip_keeps_both_ends(self):
        text = "".join(f"line {i}\n" for i in range(5000))
        out = clip(text)
        self.assertTrue(out.startswith("line 0\n"))
        self.assertTrue(out.endswith("line 4999\n"))
        self.assertIn("not shown", out)
        self.assertLess(len(out), 6000)
        self.assertEqual(clip("short"), "short")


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
