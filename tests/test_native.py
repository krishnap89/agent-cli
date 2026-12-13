"""Native OpenAI-style tool calling (tool_format "native"), end to end against
the fake server, streamed and not."""
import json

import pytest

from agent_cli.agent import Agent, native_tool_specs
from agent_cli.config import Config
from agent_cli.llm import build_payload
from tests.fake_server import FakeServer


def _agent(tmp_path, srv, stream=True):
    cfg = Config(workdir=tmp_path, base_url=srv.base_url, model="fake-model",
                 tool_format="native", use_map=False, notes_enabled=False,
                 auto_approve=True, stream=stream, usage=False, retries=0)
    return Agent(cfg)


@pytest.mark.parametrize("stream", [True, False])
def test_native_call_round_trip(tmp_path, stream):
    (tmp_path / "a.txt").write_text("hello\n")
    script = [{"content": "Reading it.",
               "tool_calls": [{"id": "call_abc", "name": "read_file",
                               "arguments": {"path": "a.txt"}}]},
              "It says hello."]
    with FakeServer(script) as srv:
        agent = _agent(tmp_path, srv, stream)
        agent.ask("what is in a.txt?")
        first, second = srv.requests

    # tools travel in the request; the prompt has no call syntax
    assert first["tools"] == native_tool_specs(agent.cfg)
    assert first["tool_choice"] == "auto"
    assert "<tool_call>" not in first["messages"][0]["content"]

    assistant, tool = second["messages"][-2:]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "Reading it."
    assert assistant["tool_calls"] == [{
        "id": "call_abc", "type": "function",
        "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})}}]
    assert tool["role"] == "tool" and tool["tool_call_id"] == "call_abc"
    assert "hello" in tool["content"]
    assert agent.messages[-1] == {"role": "assistant", "content": "It says hello."}


def test_text_call_in_native_format_becomes_a_native_call(tmp_path):
    """A server without a tool parser leaves the call in the text: it still runs,
    and goes into the history as a native call with an id."""
    (tmp_path / "a.txt").write_text("hi\n")
    script = ['<tool_call>{"name": "read_file", "arguments": {"path": "a.txt"}}</tool_call>',
              "done"]
    with FakeServer(script) as srv:
        agent = _agent(tmp_path, srv)
        agent.ask("read a.txt")
        assistant, tool = srv.requests[1]["messages"][-2:]
    call = assistant["tool_calls"][0]
    assert assistant["content"] == "" and call["function"]["name"] == "read_file"
    assert tool == {"role": "tool", "tool_call_id": call["id"], "content": tool["content"]}
    assert "hi" in tool["content"]


def test_bad_arguments_are_answered_on_their_own_id(tmp_path):
    script = [{"tool_calls": [{"id": "c1", "name": "read_file", "arguments": "{oops"}]}, "sorry"]
    with FakeServer(script) as srv:
        agent = _agent(tmp_path, srv)
        agent.ask("go")
        tool = srv.requests[1]["messages"][-1]
    assert tool["role"] == "tool" and tool["tool_call_id"] == "c1"
    assert tool["content"].startswith("Error: Could not parse arguments of read_file")


def test_every_call_gets_a_tool_message(tmp_path):
    (tmp_path / "a").write_text("A")
    (tmp_path / "b").write_text("B")
    script = [{"tool_calls": [{"id": "x", "name": "read_file", "arguments": {"path": "a"}},
                              {"id": "y", "name": "read_file", "arguments": {"path": "b"}}]},
              "ok"]
    with FakeServer(script) as srv:
        _agent(tmp_path, srv).ask("read both")
        msgs = srv.requests[1]["messages"]
    assert [(m["role"], m.get("tool_call_id")) for m in msgs[-2:]] == [("tool", "x"), ("tool", "y")]


def test_text_formats_send_no_tools(tmp_path):
    for fmt in ("xml", "action"):
        with FakeServer(["hi"]) as srv:
            agent = _agent(tmp_path, srv)
            agent.cfg.tool_format = fmt
            agent.sync_format()
            agent.ask("hello")
            assert "tools" not in srv.requests[0]


def test_payload_tools_only_when_given():
    cfg = Config(usage=False)
    assert "tools" not in build_payload(cfg, [])
    assert build_payload(cfg, [], tools=[{"type": "function"}])["tool_choice"] == "auto"
