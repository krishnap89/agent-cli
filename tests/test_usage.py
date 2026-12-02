from agent_cli.config import Config
from agent_cli.llm import Reply, build_payload, chat
from agent_cli.usage import TurnUsage

from tests.fake_server import FakeServer


def _cfg(url: str, **kw) -> Config:
    return Config(base_url=url, model="fake-model", retries=0, **kw)


def _reply(content="", usage=None, gen=None) -> Reply:
    r = Reply(content, "stop", "")
    r.usage = usage or {}
    r.gen_seconds = gen
    return r


def test_line_sums_calls_and_shows_cache_and_rate():
    u = TurnUsage()
    u.add(_reply(usage={"prompt_tokens": 9000, "completion_tokens": 300,
                        "prompt_tokens_details": {"cached_tokens": 8000}}, gen=5.0))
    u.add(_reply(usage={"prompt_tokens": 3300, "completion_tokens": 100}, gen=5.0))
    assert u.line() == "↑ 12.3k (8.0k cached) ↓ 400 · 40 tok/s"


def test_line_estimates_without_usage():
    u = TurnUsage.of(_reply(content="x" * 400, gen=1.0))
    assert u.line() == "↓ ~100 · ~100 tok/s"


def test_line_skips_rate_without_timing():
    u = TurnUsage.of(_reply(usage={"prompt_tokens": 50, "completion_tokens": 5}))
    assert u.line() == "↑ 50 ↓ 5"


def test_line_none_when_nothing_counted():
    assert TurnUsage().line() is None


def test_payload_asks_for_usage_only_when_streaming():
    cfg = Config(usage=True)
    assert build_payload(cfg, [], stream=True)["stream_options"] == {"include_usage": True}
    assert "stream_options" not in build_payload(cfg, [], stream=False)
    assert "stream_options" not in build_payload(Config(usage=False), [], stream=True)


def test_stream_reply_carries_usage_and_timing():
    with FakeServer(["hello"]) as srv:
        reply = chat(_cfg(srv.base_url, stream=True), [{"role": "user", "content": "hi"}])
    assert reply.content == "hello"
    assert reply.usage["completion_tokens"] == 30
    assert reply.gen_seconds is not None


def test_server_rejecting_stream_options_is_retried_without_it():
    with FakeServer(["one", "two"], reject_stream_options=True) as srv:
        cfg = _cfg(srv.base_url, stream=True)
        assert chat(cfg, [{"role": "user", "content": "hi"}]).content == "one"
        assert cfg.usage is False  # not asked again
        assert chat(cfg, [{"role": "user", "content": "hi"}]).content == "two"
        assert [("stream_options" in r) for r in srv.requests] == [True, False, False]


def test_agent_footer_shows_turn_tokens():
    import io
    import time
    from rich.console import Console
    from agent_cli import agent
    buf = io.StringIO()
    old, agent.console = agent.console, Console(file=buf, width=120)
    try:
        agent.Agent._print_footer(time.monotonic() - 2, 1, "↑ 50 ↓ 5")
    finally:
        agent.console = old
    assert "done in 2.0s, 1 tool call · ↑ 50 ↓ 5" in buf.getvalue()


def test_agent_turn_prints_token_line(tmp_path):
    import io
    from rich.console import Console
    from agent_cli import agent
    buf = io.StringIO()
    old, agent.console = agent.console, Console(file=buf, width=120)
    try:
        with FakeServer(["The answer is 4."]) as srv:
            cfg = _cfg(srv.base_url, stream=True, workdir=tmp_path)
            agent.Agent(cfg, chat_only=True).ask("2+2?")
    finally:
        agent.console = old
    assert "↑ 1.2k (1.0k cached) ↓ 30" in buf.getvalue()


def test_coder_prints_one_line_for_edit_and_retry(tmp_path):
    import io
    from rich.console import Console
    from agent_cli import coder as coder_mod
    (tmp_path / "a.py").write_text("x = 1\n")
    bad = "a.py\n```python\n<<<<<<< SEARCH\nnot there\n=======\nx = 2\n>>>>>>> REPLACE\n```\n"
    good = "a.py\n```python\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n>>>>>>> REPLACE\n```\n"
    buf = io.StringIO()
    old, coder_mod.console = coder_mod.console, Console(file=buf, width=120)
    try:
        with FakeServer([bad, good]) as srv:
            cfg = _cfg(srv.base_url, stream=True, workdir=tmp_path, auto_approve=True,
                       lint_enabled=False)
            c = coder_mod.Coder(cfg, mode="code")
            c.add(["a.py"])
            c.send("make x 2")
    finally:
        coder_mod.console = old
    out = buf.getvalue()
    assert (tmp_path / "a.py").read_text() == "x = 2\n"
    assert out.count("↓ 60") == 1, out  # both calls (30 + 30) on one line
