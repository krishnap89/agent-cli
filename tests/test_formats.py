"""Switching the tool-call format (xml / action) without restarting agent."""
from unittest import mock

from agent_cli import main
from agent_cli.agent import Agent
from agent_cli.config import Config
from agent_cli.llm import Reply

from tests import test_folders


def test_split_model_arg():
    assert main._split_model_arg(" qwen action") == ("qwen", "action")
    assert main._split_model_arg("qwen xml") == ("qwen", "xml")
    assert main._split_model_arg("gpt native") == ("gpt", "native")
    assert main._split_model_arg("qwen") == ("qwen", None)
    assert main._split_model_arg("action") == ("action", None)  # a model called action
    assert main._split_model_arg("") == ("", None)


def _agent(tmp_path, **kw):
    return Agent(Config(workdir=tmp_path, notes_enabled=False, tool_format="xml", **kw))


def test_sync_format_rebuilds_prompt_and_clears_history(tmp_path):
    agent = _agent(tmp_path)
    assert "<tool_call>" in agent.messages[0]["content"]
    agent.messages.append({"role": "user", "content": "hi"})
    agent.cfg.tool_format = "action"
    assert agent.sync_format() is True
    assert len(agent.messages) == 1
    assert "ACTION" in agent.messages[0]["content"]
    assert agent.sync_format() is False  # already in step


def test_sync_format_without_history_reports_nothing_cleared(tmp_path):
    agent = _agent(tmp_path)
    agent.cfg.tool_format = "action"
    assert agent.sync_format() is False
    assert "ACTION" in agent.messages[0]["content"]


def test_sync_format_keeps_chat_history(tmp_path):
    agent = Agent(Config(workdir=tmp_path, notes_enabled=False, tool_format="xml"), chat_only=True)
    agent.messages.append({"role": "user", "content": "hi"})
    agent.cfg.tool_format = "action"
    assert agent.sync_format() is False
    assert len(agent.messages) == 2
    agent.set_mode(False)  # /agent: now the action prompt
    assert "ACTION" in agent.messages[0]["content"]


class FormatReplTest(test_folders.ReplCase):
    # Only the agent REPL helper: subclassing AgentReplTest would run its tests again here.
    module = main
    repl = test_folders.AgentReplTest.repl

    def system_prompts(self):
        return [msgs[0]["content"] for _, msgs in self.sent]

    def test_format_command_switches_and_clears_history(self):
        out = self.repl("first", "/format action", "second")
        assert "Tool format: action" in out and "history cleared" in out
        first, second = self.system_prompts()
        assert "ACTION" not in first.split("\n")[0] and "ACTION" in second
        assert [m["content"] for m in self.sent[1][1][1:]] == ["second"]

    def test_format_shows_current_and_rejects_others(self):
        out = self.repl("/format", "/format json")
        assert "Tool format: xml" in out
        assert "Usage: /format xml|action" in out

    def test_model_with_format(self):
        with mock.patch("agent_cli.llm.list_models", return_value=["nemo"]):
            out = self.repl("/model nemo action", "question")
        cfg, msgs = self.sent[0]
        assert (cfg.model, cfg.tool_format) == ("nemo", "action")
        assert "ACTION" in msgs[0]["content"]
        assert "Model: nemo" in out and "Tool format: action" in out

    def test_model_alone_keeps_format(self):
        with mock.patch("agent_cli.llm.list_models", return_value=["nemo"]):
            self.repl("/format action", "/model nemo", "question")
        assert self.sent[0][0].tool_format == "action"

    def test_format_follows_cd_into_existing_session(self):
        out = self.repl("question", f"/cd {self.b}", "/format action", "/cd alpha", "again")
        assert "Tool format here is now action" in out
        cfg, msgs = self.sent[-1]
        assert cfg.tool_format == "action" and "ACTION" in msgs[0]["content"]
        assert [m["content"] for m in msgs[1:]] == ["again"]  # alpha's xml history is gone

    def test_format_option_at_start(self):
        with mock.patch.object(main, "Config", self.cfg()), \
                mock.patch.object(main, "read_message", self.read(["question"])), \
                mock.patch("agent_cli.agent.console", self.console), \
                mock.patch("agent_cli.agent.chat", self.chat):
            main.main(prompt=None, yes=False, model=None, base_url=None, tool_format="action",
                      workdir=self.a, check=False, chat_only=False, show_map=None,
                      init_notes=False, review=None, version=False)
        assert "action format" in self.out.getvalue()
        assert self.sent[0][0].tool_format == "action"

    def test_empty_replies_suggest_action_format(self):
        self.chat = lambda cfg, messages, **kw: Reply(content="", reasoning="", finish_reason="stop")
        assert "/format action" in self.repl("question")
