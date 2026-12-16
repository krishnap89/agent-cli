"""A UI that records what it is asked to show, and answers confirms from a script."""
from contextlib import contextmanager

from agent_cli.ui import UI, StatusHandle, plain


class FakeUI(UI):
    def __init__(self, answers=()):
        self.events = []  # (kind, ...) in the order they happened
        self.answers = list(answers)  # confirm answers; when empty, the default

    def say(self, text=None, style="", **terminal):
        self.events.append(("say", plain(text, terminal.get("markup", True))))

    @contextmanager
    def status(self, text, timer=False):
        self.events.append(("status", plain(text), timer))
        yield StatusHandle(lambda t: self.events.append(("status_update", plain(t))))
        self.events.append(("status_end",))

    def confirm(self, question, default, labels=None):
        answer = self.answers.pop(0) if self.answers else default
        self.events.append(("confirm", plain(question), default, answer))
        return answer

    def stream(self, delta):
        self.events.append(("stream", delta))

    def thought(self, delta):
        self.events.append(("thought", delta))

    def tool_start(self, id, title, kind, detail):
        self.events.append(("tool_start", id, title, kind, detail))

    def tool_done(self, id, status, output, diff=None):
        self.events.append(("tool_done", id, status, output, diff))

    def plan(self, entries):
        self.events.append(("plan", entries))

    # ---- helpers for assertions ----

    def of(self, kind):
        return [e for e in self.events if e[0] == kind]

    def said(self) -> str:
        return "\n".join(e[1] for e in self.of("say"))
