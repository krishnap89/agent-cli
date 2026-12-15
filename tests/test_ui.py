"""The UI interface: everything Coder, Agent and Tools show or ask goes through it.

A recording FakeUI stands in for the terminal; the terminal itself must stay
silent while one is given."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rich.console import Console
from rich.prompt import Confirm
from rich.text import Text

from agent_cli import llm
from agent_cli.agent import Agent
from agent_cli.coder import Coder
from agent_cli.config import Config
from agent_cli.llm import Reply
from agent_cli.tools import Tools
from agent_cli.ui import TerminalUI, as_ui, plain
from tests.fake_server import FakeServer
from tests.fake_ui import FakeUI

# Every module that has a console of its own
MODULES = ("agent", "tools", "coder", "busy", "notes", "folders", "writing",
           "micro.loop", "micro.analysis", "micro.jira_plan")


def call(name, **args):
    return "<tool_call>\n" + json.dumps({"name": name, "arguments": args}) + "\n</tool_call>"


class UITestCase(unittest.TestCase):
    """A temp project, and a terminal that fails the test if anything reaches it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.terminal = io.StringIO()
        screen = Console(file=self.terminal, width=200)
        for module in MODULES:
            self._patch(f"agent_cli.{module}.console", screen)
        p = mock.patch.object(Confirm, "ask", side_effect=AssertionError("prompted in the terminal"))
        p.start()
        self.addCleanup(p.stop)

    def _patch(self, target, value):
        p = mock.patch(target, value)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.assertEqual(self.terminal.getvalue(), "", "output bypassed the UI")

    def cfg(self, **kw):
        base = dict(workdir=self.root, use_map=False, notes_enabled=False, auto_approve=False,
                    usage=False, tool_format="xml")
        base.update(kw)
        return Config(**base)


class AgentUITest(UITestCase):
    def ask(self, replies, ui, **cfg):
        """Run one agent turn against scripted replies; returns the chat calls' kwargs."""
        replies, seen = iter(replies), []

        def chat(cfg, messages, **kw):
            seen.append(kw)
            reply = next(replies)
            if kw.get("on_delta"):
                for piece in (reply.content[:5], reply.content[5:]):
                    kw["on_delta"](piece)
            return reply

        agent = Agent(self.cfg(**cfg), ui=ui)
        with mock.patch("agent_cli.agent.chat", chat):
            agent.ask("go")
        return seen

    def test_approved_write_shows_diff_asks_and_reports_the_change(self):
        ui = FakeUI(answers=[True])
        self.ask([Reply(call("write_file", path="new.py", content="x = 1\n"), "stop", ""),
                  Reply("done", "stop", "")], ui)
        self.assertEqual((self.root / "new.py").read_text(), "x = 1\n")
        (start,) = ui.of("tool_start")
        self.assertEqual(start[2:4], ("write_file", "edit"))
        self.assertEqual(json.loads(start[4]), {"path": "new.py", "content": "x = 1\n"})
        self.assertIn("~ new.py (+1 -0)", ui.said())
        self.assertIn("+x = 1", ui.said())
        self.assertEqual(ui.of("confirm"), [("confirm", "Allow: write new.py (6 chars)", True, True)])
        (done,) = ui.of("tool_done")
        self.assertEqual(done[1:4], (start[1], "completed", "Wrote new.py"))
        self.assertEqual(done[4], [{"path": "new.py", "old_text": None, "new_text": "x = 1\n"}])
        # the diff is shown before the question, the result after it
        kinds = [e[0] for e in ui.events]
        self.assertLess(kinds.index("tool_start"), kinds.index("confirm"))
        self.assertLess(kinds.index("confirm"), kinds.index("tool_done"))

    def test_denied_edit_changes_nothing_and_reports_no_diff(self):
        (self.root / "a.py").write_text("x = 1\n")
        ui = FakeUI(answers=[False])
        self.ask([Reply(call("edit_file", path="a.py", old_str="1", new_str="2"), "stop", ""),
                  Reply("ok", "stop", "")], ui)
        self.assertEqual((self.root / "a.py").read_text(), "x = 1\n")
        self.assertEqual(ui.of("confirm")[0][1:], ("Allow: edit a.py", True, False))
        (done,) = ui.of("tool_done")
        self.assertEqual(done[2:], ("completed", "User denied the edit.", None))

    def test_patch_reports_every_file_it_changed(self):
        (self.root / "a.py").write_text("a\n")
        ui = FakeUI(answers=[True])
        edits = [{"path": "a.py", "old_str": "a", "new_str": "b"},
                 {"path": "n/c.py", "old_str": "", "new_str": "c\n"}]
        self.ask([Reply(call("apply_patch", edits=edits), "stop", ""), Reply("ok", "stop", "")], ui)
        diff = ui.of("tool_done")[0][4]
        self.assertEqual(diff, [{"path": "a.py", "old_text": "a\n", "new_text": "b\n"},
                                {"path": "n/c.py", "old_text": None, "new_text": "c\n"}])

    def test_hidden_characters_make_enter_mean_no(self):
        ui = FakeUI(answers=[False])
        self.ask([Reply(call("write_file", path="e", content="a\x1b[8m\n"), "stop", ""),
                  Reply("ok", "stop", "")], ui)
        self.assertIn("Hidden characters", ui.said())
        self.assertIs(ui.of("confirm")[0][2], False)
        self.assertFalse((self.root / "e").exists())

    def test_command_asks_then_runs_with_a_timer(self):
        ui = FakeUI(answers=[True])
        self.ask([Reply(call("run_command", command="echo hi"), "stop", ""),
                  Reply("ok", "stop", "")], ui)
        self.assertEqual(ui.of("confirm")[0][1], "Allow: run `echo hi`")
        self.assertIn(("status", "running echo hi", True), ui.events)
        start, done = ui.of("tool_start")[0], ui.of("tool_done")[0]
        self.assertEqual(start[3], "execute")
        self.assertIn("hi", done[3])
        self.assertEqual(done[2], "completed")

    def test_failed_tool_is_reported_as_failed(self):
        ui = FakeUI()
        self.ask([Reply(call("read_file", path="missing.txt"), "stop", ""),
                  Reply("ok", "stop", "")], ui)
        (done,) = ui.of("tool_done")
        self.assertEqual(done[2], "failed")
        self.assertTrue(done[3].startswith("Error:"))
        self.assertEqual(ui.of("tool_start")[0][3], "read")

    def test_todo_updates_the_plan(self):
        ui = FakeUI()
        items = [{"text": "one", "status": "done"}, {"text": "two", "status": "in_progress"},
                 {"text": "three"}]
        self.ask([Reply(call("todo", action="set", items=items), "stop", ""),
                  Reply("ok", "stop", "")], ui)
        self.assertEqual(ui.of("plan"), [("plan", [
            {"content": "one", "status": "completed"},
            {"content": "two", "status": "in_progress"},
            {"content": "three", "status": "pending"}])])

    def test_native_calls_keep_their_ids(self):
        ui = FakeUI()
        reply = Reply("", "tool_calls", "", tool_calls=[
            {"id": "abc", "name": "list_dir", "arguments": "{}"}])
        self.ask([reply, Reply("ok", "stop", "")], ui, tool_format="native")
        self.assertEqual(ui.of("tool_start")[0][1], "abc")
        self.assertEqual(ui.of("tool_done")[0][1], "abc")

    def test_answer_thinking_stream_status_and_footer(self):
        ui = FakeUI()
        seen = self.ask([Reply("Plain **answer** :smile:", "stop", "Hmm.\nThe answer is plain.")],
                        ui, show_thinking=True)
        self.assertIs(seen[0]["on_delta"].__self__, ui)
        self.assertEqual("".join(e[1] for e in ui.of("stream")), "Plain **answer** :smile:")
        self.assertEqual(ui.of("thought"), [("thought", "The answer is plain.")])
        self.assertEqual(ui.of("status")[0], ("status", "waiting for model...", False))
        said = ui.said()
        self.assertIn("Plain **answer** :smile:", said)  # the markdown source
        self.assertRegex(said, r"done in \d")

    def test_model_errors_go_to_the_ui(self):
        ui = FakeUI()
        agent = Agent(self.cfg(), ui=ui)
        with mock.patch("agent_cli.agent.chat", side_effect=llm.LLMError("HTTP 500 [boom]")):
            agent.ask("go")
        self.assertIn("HTTP 500 [boom]", ui.said())


class CoderUITest(UITestCase):
    def coder(self, ui, **cfg):
        c = Coder(self.cfg(lint_enabled=False, **cfg), ui=ui)
        (self.root / "a.py").write_text("x = 1\n")
        c.add(["a.py"])
        return c

    EDITS = ("Changing it.\n\na.py\n```python\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n```\n\n"
             "b.py\n```python\n<<<<<<< SEARCH\n=======\ny = 1\n>>>>>>> REPLACE\n```\n")

    def send(self, c, text):
        with mock.patch("agent_cli.coder.chat", lambda *a, **k: Reply(text, "stop", "")):
            c.send("change it")

    def test_edits_ask_before_creating_and_say_what_was_applied(self):
        ui = FakeUI(answers=[True])
        c = self.coder(ui)
        self.send(c, self.EDITS)
        self.assertEqual((self.root / "a.py").read_text(), "x = 2\n")
        self.assertEqual((self.root / "b.py").read_text(), "y = 1\n")
        self.assertEqual(ui.of("confirm"), [("confirm", "Create new file b.py?", True, True)])
        said = ui.said()
        self.assertIn("Added a.py (editable)", said)
        self.assertIn("Changing it.", said)
        self.assertIn("<<<<<<< SEARCH\nx = 1", said)  # the edit block, as shown
        self.assertIn("Applied edits to a.py, b.py", said)

    def test_declined_new_file_is_not_created(self):
        ui = FakeUI(answers=[False])
        c = self.coder(ui, max_reflections=0)
        self.send(c, self.EDITS)
        self.assertFalse((self.root / "b.py").exists())
        self.assertEqual((self.root / "a.py").read_text(), "x = 2\n")
        self.assertIn("Some edits still failed", ui.said())

    def test_undo_and_diff_are_shown_through_the_ui(self):
        ui = FakeUI(answers=[True])
        c = self.coder(ui)
        self.send(c, self.EDITS)
        c.show_diff()
        c.undo()
        said = ui.said()
        self.assertIn("+x = 2", said)
        self.assertIn("Restored a.py", said)
        self.assertIn("Removed new file b.py", said)

    def test_run_shows_output_and_asks_to_share_it(self):
        ui = FakeUI(answers=[True])
        c = self.coder(ui)
        c.run("echo ran")
        self.assertIn(("status", "running echo ran", True), ui.events)
        self.assertEqual(ui.of("confirm")[-1][1:], ("Add the output to the chat?", False, True))
        self.assertIn("ran", ui.said())
        self.assertIn("ran", c.history[-2]["content"])

    def test_model_reply_streams_to_the_ui(self):
        ui = FakeUI()
        c = self.coder(ui)
        c.mode = "ask"

        def chat(cfg, messages, **kw):
            kw["on_delta"]("Just ")
            kw["on_delta"]("text.")
            return Reply("Just text.", "stop", "")

        with mock.patch("agent_cli.coder.chat", chat):
            c.send("explain")
        self.assertEqual([e[1] for e in ui.of("stream")], ["Just ", "text."])
        self.assertIn("Just text.", ui.said())


class ToolsDefaultTest(unittest.TestCase):
    def test_without_a_ui_tools_print_with_their_own_console(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with mock.patch("agent_cli.tools.console", Console(file=out, width=200)), \
                    mock.patch("agent_cli.tools.Confirm.ask", return_value=False) as ask:
                t = Tools(Config(workdir=Path(tmp), auto_approve=False))
                self.assertEqual(t.run("write_file", {"path": "f", "content": "z\n"}),
                                 "User denied the write.")
            self.assertIn("~ f (+1 -0)", out.getvalue())
            self.assertEqual(ask.call_args[0][0].plain, "Allow: write f (2 chars)")


class TerminalUITest(unittest.TestCase):
    def test_say_and_confirm_use_the_console_and_prompt_given(self):
        out = io.StringIO()
        console = Console(file=out, width=80, color_system=None)
        prompt = mock.Mock()
        prompt.ask.return_value = False
        ui = TerminalUI(console, lambda: prompt)
        ui.say("[red]hi[/red]")
        ui.say("[x]", markup=False)
        ui.say()
        self.assertEqual(out.getvalue(), "hi\n[x]\n\n")
        self.assertFalse(ui.confirm("Go?", default=True))
        prompt.ask.assert_called_once_with("Go?", default=True)

    def test_console_function_is_looked_up_on_every_call(self):
        first, second = io.StringIO(), io.StringIO()
        current = [Console(file=first)]
        ui = TerminalUI(lambda: current[0])
        ui.say("one")
        current[0] = Console(file=second)
        ui.say("two")
        self.assertEqual((first.getvalue(), second.getvalue()), ("one\n", "two\n"))

    def test_tool_lines_by_kind(self):
        out = io.StringIO()
        ui = TerminalUI(Console(file=out, width=200, color_system=None))
        ui.tool_start("1", "read_file", "read", json.dumps({"path": "[b]x"}))
        ui.tool_done("1", "completed", "a\nb\nc")
        ui.tool_start("2", "search", "search", "{}")
        ui.tool_done("2", "failed", "Error: [bad]")
        self.assertEqual(out.getvalue(), '> read_file {"path": "[b]x"}\n  3 lines\n'
                                         "> search {}\nError: [bad]\n")

    def test_timer_status_under_another_spinner_does_nothing(self):
        console = Console(file=io.StringIO(), force_terminal=True)
        ui = TerminalUI(console)
        with ui.status("outer") as outer:
            outer.update("still outer")
            with ui.status(Text("running x"), timer=True) as inner:
                inner.update("running y")

    def test_as_ui_wraps_a_console(self):
        console = Console(file=io.StringIO())
        ui = as_ui(console)
        self.assertIsInstance(ui, TerminalUI)
        self.assertIs(ui.console, console)
        self.assertIs(as_ui(ui), ui)

    def test_plain(self):
        self.assertEqual(plain("[dim]a[/dim]"), "a")
        self.assertEqual(plain("[dim]a", markup=False), "[dim]a")
        self.assertEqual(plain("x [/nope] y"), "x [/nope] y")  # not valid markup: as is
        self.assertEqual(plain(Text("t")), "t")
        self.assertEqual(plain(None), "")


class OnDeltaTest(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer(["Hello there"])
        self.server.start()
        self.addCleanup(self.server.stop)

    def cfg(self, stream):
        return Config(base_url=self.server.base_url, stream=stream, usage=False, retries=0)

    def test_streamed_answer_arrives_piece_by_piece(self):
        pieces = []
        reply = llm.chat(self.cfg(True), [{"role": "user", "content": "hi"}], on_delta=pieces.append)
        self.assertEqual(reply.content, "Hello there")
        self.assertEqual("".join(pieces), "Hello there")

    def test_unstreamed_answer_arrives_whole(self):
        pieces = []
        llm.chat(self.cfg(False), [{"role": "user", "content": "hi"}], on_delta=pieces.append)
        self.assertEqual(pieces, ["Hello there"])

    def test_without_on_delta_nothing_changes(self):
        self.assertEqual(llm.chat(self.cfg(True), [{"role": "user", "content": "hi"}]).content,
                         "Hello there")


class OnDeltaThinkingTest(unittest.TestCase):
    def test_thinking_is_not_sent_to_on_delta(self):
        chunks = [{"choices": [{"delta": {"reasoning_content": "let me think"}}]},
                  {"choices": [{"delta": {"content": "An"}}]},
                  {"choices": [{"delta": {"content": "swer"}, "finish_reason": "stop"}]}]
        lines = [f"data: {json.dumps(c)}\n".encode() for c in chunks] + [b"data: [DONE]\n"]
        pieces = []
        reply = llm._read_stream(Config(), iter(lines), None, "", pieces.append)
        self.assertEqual(pieces, ["An", "swer"])
        self.assertEqual(reply.reasoning, "let me think")


class IntentUITest(unittest.TestCase):
    def test_route_asks_through_the_ui(self):
        from agent_cli import intent
        ui = FakeUI(answers=[False])
        cfg = Config(intent_routing=True, auto_approve=False)
        found = intent.Intent(intent.TEST_GEN, "Foo", "")
        with mock.patch.object(intent, "classify", return_value=found):
            self.assertFalse(intent.route(cfg, mock.Mock(), "add tests for Foo", ui))
        self.assertEqual(ui.of("status")[0][1], "routing...")
        self.assertIn("Detected: generate tests for Foo", ui.said())
        self.assertEqual(ui.of("confirm")[0][1:], ("Run this?", True, False))


if __name__ == "__main__":
    unittest.main()
