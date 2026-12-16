"""Slash commands over ACP (/review, /test-gen, /doc, /compile) against the fake
ACP client, the fake model server and a fake gradlew."""
import json
import os
import stat
import subprocess
import time
from pathlib import Path

from tests.test_acp import EDIT, NEW, OLD, AcpTestCase
from tests.test_testgen import _setup_android_project

VM = "app/src/main/java/com/example/app/LoginViewModel.kt"
TEST = "app/src/test/java/com/example/app/LoginViewModelTest.kt"
ALL = ["review", "test-gen", "doc", "compile"]

PLAN = "1. login success -> state.success is true\n2. wrong password -> state.success is false"
TEST_BODY = ("package com.example.app\n\nimport org.junit.Test\n\nclass LoginViewModelTest {\n"
             "    @Test\n    fun login_success() {}\n\n"
             "    @Test\n    fun login_wrong_password() {}\n}\n")
WRITE = f"{TEST}\n```kotlin\n<<<<<<< SEARCH\n=======\n{TEST_BODY}>>>>>>> REPLACE\n```\n"
FIX = (f"login_wrong_password: CODE_BUG - login ignores a wrong password\n\n{TEST}\n```kotlin\n"
       "<<<<<<< SEARCH\n    @Test\n    fun login_wrong_password() {}\n=======\n"
       "    // SUSPECTED BUG: login ignores a wrong password\n"
       "    @Ignore(\"Suspected bug\")\n    @Test\n    fun login_wrong_password() {}\n"
       ">>>>>>> REPLACE\n```\n")

# Compiles; the first test run has a failure, the next one passes.
TESTGEN_GRADLEW = r"""#!/bin/sh
cd "$(dirname "$0")"
echo "$@" >> .gradlew_args
case "$*" in
  *--tests*)
    D=app/build/test-results/testDebugUnitTest
    mkdir -p $D
    F=$D/TEST-com.example.app.LoginViewModelTest.xml
    if [ -f .tests_ran ]; then
      echo '<testsuite><testcase name="login_success"/><testcase name="login_wrong_password"><skipped/></testcase></testsuite>' > $F
      echo "BUILD SUCCESSFUL"
      exit 0
    fi
    touch .tests_ran
    echo '<testsuite><testcase name="login_success"/><testcase name="login_wrong_password"><failure message="expected false">trace</failure></testcase></testsuite>' > $F
    echo "1 test failed"
    exit 1;;
  *)
    echo "Compiling"
    echo "BUILD SUCCESSFUL"
    exit 0;;
esac
"""


class CommandsTestCase(AcpTestCase):
    def android(self, gradlew: str = "") -> None:
        _setup_android_project(self.root)
        if gradlew:
            self.gradlew(gradlew)

    def gradlew(self, script: str) -> None:
        path = self.root / "gradlew"
        path.write_text(script)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def session(self, script, mode="code", permission=lambda p: "allow", **env):
        c = self.client(script, permission=permission, **dict({"AGENT_TOOL_FORMAT": "xml"}, **env))
        sid = c.new_session(self.root)
        if mode != "code":
            c.request("session/set_mode", {"sessionId": sid, "modeId": mode})
        return c, sid

    def abs(self, rel: str) -> str:
        return str(self.root.resolve() / rel)

    @staticmethod
    def permissions(c):
        return [r["params"] for r in c.agent_requests if r["method"] == "session/request_permission"]

    @staticmethod
    def calls(c, kind=None):
        return [u for u in c.of("tool_call") if kind is None or u["kind"] == kind]

    @staticmethod
    def final(c, call_id):
        return [u for u in c.of("tool_call_update") if u["toolCallId"] == call_id][-1]

    @staticmethod
    def shown(update) -> str:
        return "".join(item["content"]["text"] for item in update.get("content") or []
                       if item["type"] == "content")

    def commands(self, c):
        return [[cmd["name"] for cmd in u["availableCommands"]]
                for u in c.of("available_commands_update")]


class AdvertiseTest(CommandsTestCase):
    def test_commands_per_mode(self):
        c = self.client([])
        sid = c.new_session(self.root)
        c.wait_for(lambda: c.of("available_commands_update"))
        self.assertEqual(self.commands(c), [ALL])  # code, the default mode
        first = c.of("available_commands_update")[0]["availableCommands"]
        self.assertEqual({cmd["name"]: cmd["input"]["hint"] for cmd in first}, {
            "review": "uncommitted changes, staged, <branch>, A..B, or files",
            "test-gen": "<Class> [method]",
            "doc": "<class, file or folder>",
            "compile": "[all]"})
        self.assertTrue(all(cmd["description"] for cmd in first))
        # sent after the session/new answer, so the client knows the session
        answer = next(i for i, line in enumerate(c.lines) if b'"sessionId"' in line and b'"result"' in line)
        update = next(i for i, line in enumerate(c.lines) if b"available_commands_update" in line)
        self.assertLess(answer, update)
        for mode, names in (("ask", ["review"]), ("agent", ALL), ("code", ALL)):
            c.request("session/set_mode", {"sessionId": sid, "modeId": mode})
            c.wait_for(lambda: len(c.of("available_commands_update")) == len(self.commands(c)) and
                       c.of("current_mode_update")[-1]["currentModeId"] == mode)
            self.assertEqual(self.commands(c)[-1], names, mode)

    def test_unknown_names_go_to_the_model(self):
        c, sid = self.session(["Not a command."])
        self.assertEqual(c.prompt(sid, "/frobnicate the widget"), "end_turn")
        self.assertEqual(self.server.requests[0]["messages"][-1]["content"], "/frobnicate the widget")

    def test_a_command_of_another_mode(self):
        c, sid = self.session([], mode="ask")
        self.assertEqual(c.prompt(sid, "/doc hello.py"), "end_turn")
        self.assertEqual(c.text(), "/doc works in Code and Agent modes.\n\n")
        self.assertFalse(self.server.requests)


class ReviewTest(CommandsTestCase):
    def test_review_then_fix(self):
        asked = []
        c, sid = self.session(["1. **High** hello.py:2 greets no one by name.\n3. **Low** naming.", EDIT],
                              permission=lambda p: asked.append(p) or "allow")
        self.assertEqual(c.prompt(sid, "/review", self.link()), "end_turn")
        read = self.calls(c, "read")[0]
        self.assertEqual(read["locations"], [{"path": self.abs("hello.py")}])
        self.assertEqual(self.final(c, read["toolCallId"])["status"], "completed")
        self.assertIn("greets no one by name", c.text())  # the findings, as the message
        # the linked file was the review's target; adding it to the chat is a permission request
        self.assertEqual([p["toolCall"]["title"] for p in asked], ["Add them so you can ask for fixes?"])
        # kept in the history: "fix 1" works next
        self.assertEqual(c.prompt(sid, "fix 1"), "end_turn")
        sent = json.dumps(self.server.requests[-1]["messages"])
        self.assertIn("greets no one by name", sent)
        self.assertEqual((self.root / "hello.py").read_text(), NEW)

    def test_review_asks_to_add_the_files(self):
        (self.root / "other.py").write_text("x = 1\n")
        asked = []
        c, sid = self.session(["1. **Low** other.py:1 x is unused."],
                              permission=lambda p: asked.append(p) or "allow")
        self.assertEqual(c.prompt(sid, "/review other.py"), "end_turn")
        [question] = asked
        self.assertIn("Add them", question["toolCall"]["title"])
        self.assertEqual([o["kind"] for o in question["options"]], ["allow_once", "reject_once"])
        self.server.reset(["Sure."])
        c.prompt(sid, "fix 1")
        self.assertIn("x = 1", json.dumps(self.server.requests[-1]["messages"]))  # now in the chat

    def test_split_review_chunks_are_tool_calls(self):
        # uncommitted changes in two files, over half the context budget: one chunk per file
        (self.root / "other.py").write_text("x = 1\n")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "init"]):
            subprocess.run(git + args, cwd=self.root, check=True, capture_output=True)
        (self.root / "hello.py").write_text(NEW)
        (self.root / "other.py").write_text("x = 1\n" * 80)
        c, sid = self.session(["hello.py: fine.", "other.py: repeats itself.", "Merged: other.py repeats."],
                              AGENT_CONTEXT_CHARS="400")
        self.assertEqual(c.prompt(sid, "/review"), "end_turn")
        chunks = self.calls(c, "think")
        self.assertEqual([t["title"] for t in chunks], ["Review hello.py", "Review other.py"])
        self.assertEqual(chunks[0]["locations"], [{"path": self.abs("hello.py")}])
        self.assertEqual(self.shown(self.final(c, chunks[1]["toolCallId"])), "other.py: repeats itself.")
        # each chunk's findings stay in its tool call; the merged review is the message
        self.assertIn("Merged: other.py repeats.", c.text())
        self.assertNotIn("repeats itself", c.text())

    def test_agent_mode_keeps_the_review_for_the_agent(self):
        c, sid = self.session(["1. **High** hello.py:2 greets no one by name.", "On it."], mode="agent")
        self.assertEqual(c.prompt(sid, "/review hello.py"), "end_turn")
        self.assertFalse(self.permissions(c))  # the agent reads files itself: nothing to add
        self.assertEqual(c.prompt(sid, "fix 1"), "end_turn")
        messages = self.server.requests[-1]["messages"]
        self.assertIn("<tool_call>", messages[0]["content"])  # the agent loop
        self.assertIn("greets no one by name", json.dumps(messages))


class TestGenTest(CommandsTestCase):
    def test_end_to_end(self):
        self.android(TESTGEN_GRADLEW)
        c, sid = self.session([PLAN, WRITE, FIX])
        self.assertEqual(c.prompt(sid, f"/test-gen {VM}", timeout=60), "end_turn")
        plan_question = self.permissions(c)[0]
        self.assertEqual(plan_question["toolCall"]["title"], "Accept this test plan?")
        self.assertEqual([(o["name"], o["kind"]) for o in plan_question["options"]],
                         [("Accept plan", "allow_once"), ("Cancel", "reject_once")])
        # the test file is an edit with a diff
        create = self.calls(c, "edit")[0]
        self.assertEqual(create["content"][0]["path"], self.abs(TEST))
        self.assertIsNone(create["content"][0]["oldText"])
        self.assertIn("// SUSPECTED BUG", (self.root / TEST).read_text())
        # Gradle runs are execute tool calls with their output
        runs = self.calls(c, "execute")
        self.assertEqual([r["title"] for r in runs], [
            "Run ./gradlew :app:compileDebugUnitTestKotlin",
            "Run ./gradlew :app:testDebugUnitTest --tests com.example.app.LoginViewModelTest",
            "Run ./gradlew :app:testDebugUnitTest --tests com.example.app.LoginViewModelTest"])
        self.assertEqual([self.final(c, r["toolCallId"])["status"] for r in runs],
                         ["completed", "failed", "completed"])
        self.assertIn("1 test failed", self.shown(self.final(c, runs[1]["toolCallId"])))
        text = c.text()
        self.assertIn("login success", text)  # the plan, as the message
        self.assertIn("Suspected bug: login ignores a wrong password", text)  # in the report

    def test_plan_declined_then_revised(self):
        self.android()
        answers = ["reject"]
        c, sid = self.session([PLAN, PLAN + "\n3. reset clears the state", WRITE],
                              permission=lambda p: answers.pop(0) if answers else "allow")
        self.assertEqual(c.prompt(sid, f"/test-gen {VM}"), "end_turn")
        self.assertIn("Plan not accepted", c.text())
        self.assertFalse(self.calls(c, "edit"))
        self.assertFalse((self.root / TEST).exists())
        # the next prompt changes the plan, which is asked about again
        self.assertEqual(c.prompt(sid, "also cover reset", timeout=60), "end_turn")
        self.assertEqual(self.server.requests[1]["messages"][-1]["content"],
                         "Revise the plan: also cover reset")
        self.assertEqual([p["toolCall"]["title"] for p in self.permissions(c)][:2],
                         ["Accept this test plan?", "Accept this test plan?"])
        self.assertTrue((self.root / TEST).exists())


class DocTest(CommandsTestCase):
    SOURCE = "class Foo {\n    fun bar(x: Int): String {\n        return x.toString()\n    }\n}\n"
    REPLY = ("Foo.kt\n<<<<<<< SEARCH\nclass Foo {\n    fun bar(x: Int): String {\n=======\n"
             "/** A foo. */\nclass Foo {\n    /** Converts [x] to text. */\n    fun bar(x: Int): String {\n"
             ">>>>>>> REPLACE\n")

    def test_one_edit_per_file_with_its_diff(self):
        (self.root / "Foo.kt").write_text(self.SOURCE)
        c, sid = self.session([self.REPLY])
        self.assertEqual(c.prompt(sid, "/doc Foo.kt"), "end_turn")
        [call] = self.calls(c, "edit")
        self.assertEqual((call["title"], call["locations"]), ("Document Foo.kt", [{"path": self.abs("Foo.kt")}]))
        updates = [u for u in c.of("tool_call_update") if u["toolCallId"] == call["toolCallId"]]
        self.assertTrue(any(self.shown(u).startswith("Batch 1/1:") for u in updates))
        [asked] = self.permissions(c)
        self.assertEqual(asked["toolCall"]["toolCallId"], call["toolCallId"])
        diff = asked["toolCall"]["content"][0]
        self.assertEqual((diff["type"], diff["oldText"]), ("diff", self.SOURCE))
        self.assertIn("/** Converts [x] to text. */", diff["newText"])
        self.assertEqual(self.final(c, call["toolCallId"])["status"], "completed")
        self.assertIn("/** A foo. */", (self.root / "Foo.kt").read_text())
        self.assertNotIn("SEARCH", c.text())  # the reply is not the message, the report is

    def test_rejected_file_is_unchanged(self):
        (self.root / "Foo.kt").write_text(self.SOURCE)
        c, sid = self.session([self.REPLY], permission=lambda p: "reject")
        self.assertEqual(c.prompt(sid, "/doc Foo.kt"), "end_turn")
        self.assertEqual((self.root / "Foo.kt").read_text(), self.SOURCE)
        [call] = self.calls(c, "edit")
        self.assertEqual(self.final(c, call["toolCallId"])["status"], "failed")


class CompileTest(CommandsTestCase):
    def failing_gradlew(self) -> None:
        error = f"e: file:///{self.abs(VM)}:7:5 Unresolved reference: foo"
        self.gradlew(f'#!/bin/sh\necho "{error}"\nexit 1\n')

    def test_errors_then_the_model_fixes_them(self):
        self.android()
        self.failing_gradlew()
        c, sid = self.session(["I'll fix that."])
        self.assertEqual(c.prompt(sid, "/compile"), "end_turn")
        [run] = self.calls(c, "execute")
        self.assertEqual(run["title"], "Run ./gradlew :app:compileDebugKotlin")
        self.assertEqual(self.final(c, run["toolCallId"])["status"], "failed")
        self.assertIn("Unresolved reference: foo", c.text())  # the errors, as the message
        [asked] = self.permissions(c)
        self.assertEqual(asked["toolCall"]["title"], "Ask the model to fix them?")
        self.assertIn("Fix these compile errors", self.server.requests[-1]["messages"][-1]["content"])

    def test_fix_declined(self):
        self.android()
        self.failing_gradlew()
        c, sid = self.session([], permission=lambda p: "reject")
        self.assertEqual(c.prompt(sid, "/compile all"), "end_turn")
        self.assertFalse(self.server.requests)

    def test_cancel_kills_gradle(self):
        self.android()
        pid_file = self.root / "pid"
        self.gradlew(f'#!/bin/sh\necho $$ > "{pid_file}"\necho started\nsleep 30\n')
        c, sid = self.session([])
        id = c.start("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "/compile"}]})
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
            self.fail("gradlew is still running")
        [run] = self.calls(c, "execute")
        self.assertEqual(self.final(c, run["toolCallId"])["status"], "failed")
        # the session goes on
        self.server.reset(["Still here."])
        self.assertEqual(c.prompt(sid, "hello?"), "end_turn")

    def test_cancel_keeps_applied_edits_undoable(self):
        self.android(TESTGEN_GRADLEW.replace('echo "Compiling"', 'echo started; sleep 30'))
        c, sid = self.session([PLAN, WRITE, "unused"])
        id = c.start("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "text", "text": f"/test-gen {VM}"}]})
        c.wait_for(lambda: any("started" in self.shown(u) for u in c.of("tool_call_update")), timeout=30)
        c.notify("session/cancel", {"sessionId": sid})
        self.assertEqual(c.wait(id)["stopReason"], "cancelled")
        self.assertTrue((self.root / TEST).exists())  # written before the cancel: kept
        self.server.reset(["Ok."])
        c.prompt(sid, "what happened?")
        self.assertIn(f"I cancelled /test-gen. The edits it had already made are kept: {TEST}",
                      json.dumps(self.server.requests[-1]["messages"]))


if __name__ == "__main__":
    import unittest
    unittest.main()
