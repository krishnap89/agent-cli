"""Token counts and speed for one turn: `↑ 12.3k (9.1k cached) ↓ 840 · 38 tok/s`.

A turn can make several model calls (tool loops, edit retries), so the counts
are summed over every reply added. Counts come from the server's `usage`
field; a server that sends none gets an estimate from the reply length,
marked with `~`. Speed is output tokens over the time spent writing them
(first token to last), so a long prompt doesn't make the model look slow.
"""
from typing import Optional


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class TurnUsage:
    def __init__(self) -> None:
        self.prompt = 0
        self.cached = 0
        self.completion = 0
        self.estimated = False   # some reply had no usage, so counts are partly guessed
        self.prompt_known = False
        self.gen_seconds = 0.0   # time spent writing tokens, for replies with known timing
        self.gen_tokens = 0      # output tokens of those same replies

    @classmethod
    def of(cls, reply) -> "TurnUsage":
        usage = cls()
        usage.add(reply)
        return usage

    def add(self, reply) -> None:
        usage = getattr(reply, "usage", None) or {}
        out = usage.get("completion_tokens")
        if isinstance(out, int):
            prompt = usage.get("prompt_tokens")
            if isinstance(prompt, int):
                self.prompt += prompt
                self.prompt_known = True
            details = usage.get("prompt_tokens_details") or {}
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            if isinstance(cached, int):
                self.cached += cached
        else:
            # No usage from the server: about 4 characters a token.
            out = (len(reply.content or "") + len(reply.reasoning or "")) // 4
            self.estimated = True
        self.completion += out
        gen = getattr(reply, "gen_seconds", None)
        if gen and gen > 0 and out:
            self.gen_seconds += gen
            self.gen_tokens += out

    def line(self) -> Optional[str]:
        """The summary, or None if nothing was counted."""
        if not self.completion and not self.prompt_known:
            return None
        parts = []
        if self.prompt_known:
            up = f"↑ {_k(self.prompt)}"
            if self.cached:
                up += f" ({_k(self.cached)} cached)"
            parts.append(up)
        mark = "~" if self.estimated else ""
        parts.append(f"↓ {mark}{_k(self.completion)}")
        text = " ".join(parts)
        # A burst under 0.05s is too short to time; skip the rate.
        if self.gen_seconds >= 0.05:
            text += f" · {mark}{self.gen_tokens / self.gen_seconds:.0f} tok/s"
        return text
