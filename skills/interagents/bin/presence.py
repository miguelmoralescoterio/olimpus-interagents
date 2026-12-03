"""Who the bus expects to see, by name: pure policy, no I/O.

A name outlives its connection. When one goes away without anybody asking for it
and has not come back, a listing of the connected agents is partial, and has to
say so: an empty or short list must never read as "nobody is working".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

# Ways of leaving that nobody asked for: the agent is expected back.
DROPPED = "dropped"
EVICTED = "evicted"
SERVER_RESTART = "server_restart"
# Deliberate ones.
BYE = "bye"
DISCONNECTED = "disconnected"
RENAMED = "renamed"
UNEXPECTED = frozenset({DROPPED, EVICTED, SERVER_RESTART})


@dataclass(frozen=True)
class Missing:
    name: str
    reason: str
    gone_seconds: int


@dataclass(frozen=True)
class Report:
    warming_up: bool
    missing: tuple[Missing, ...]

    @property
    def partial(self) -> bool:
        return self.warming_up or bool(self.missing)


class Roster:
    """Names that left unasked within the last `window_seconds`.

    Right after the server starts (`warmup_seconds`) nobody can tell who is
    still on the way back, so the listing is partial regardless of names.
    Times are seconds since the epoch, supplied by the caller.
    """

    def __init__(self, *, started: float, warmup_seconds: float, window_seconds: float) -> None:
        self.started = started
        self.warmup_seconds = warmup_seconds
        self.window_seconds = window_seconds
        self._gone: dict[str, tuple[float, str]] = {}

    def joined(self, name: str) -> None:
        self._gone.pop(name, None)

    def left(self, name: str, reason: str, at: float) -> None:
        if not name:
            return
        if reason in UNEXPECTED:
            self._gone[name] = (at, reason)
        else:
            self._gone.pop(name, None)

    def report(self, now: float) -> Report:
        self._gone = {
            name: (at, reason) for name, (at, reason) in self._gone.items()
            if now - at < self.window_seconds
        }
        missing = tuple(
            Missing(name, reason, max(0, int(now - at)))
            for name, (at, reason) in sorted(self._gone.items())
        )
        return Report(warming_up=now - self.started < self.warmup_seconds, missing=missing)


def looks_unread(
    *, count: int, oldest_at: str | None, now: str, min_count: int, min_seconds: float,
) -> bool:
    """A connected agent that keeps receiving and says nothing.

    Both thresholds must be met, so a burst of fresh messages or one old one is
    not enough. `min_count` 0 turns the mark off.
    """
    if min_count <= 0 or count < min_count or not oldest_at:
        return False
    waited = datetime.fromisoformat(now) - datetime.fromisoformat(oldest_at)
    return waited.total_seconds() >= min_seconds
