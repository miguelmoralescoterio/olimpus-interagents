"""Who the bus expects to see, by name: pure policy, no I/O.

A name outlives its connection. When one goes away and has not come back, and
nobody took it off the bus on purpose, a listing of the connected agents is
partial and has to say so: a short list must never read as "nobody is working".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Collection, Mapping

# Ways of leaving after which the agent is expected back.
DROPPED = "dropped"
EVICTED = "evicted"
SERVER_RESTART = "server_restart"
# The listener was told to stop and said goodbye. That is how a monitor ends
# every time it expires and is re-armed, so it gets a grace period first.
STOPPED = "stopped"
# Deliberate ones.
DISCONNECTED = "disconnected"
RENAMED = "renamed"
EXPECTED_BACK = frozenset({DROPPED, EVICTED, SERVER_RESTART, STOPPED})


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
    """Names expected back that left within the last `window_seconds`.

    One that said goodbye counts only once `grace_seconds` have passed. A grace
    that does not fit inside the window would forget the name before ever
    reporting it, so it is cut to half the window (`grace_clamped`).

    Right after the server starts (`warmup_seconds`) nobody can tell who is
    still on the way back, so the listing is partial regardless of names.
    Times are seconds since the epoch, supplied by the caller.
    """

    def __init__(
        self, *, started: float, warmup_seconds: float, window_seconds: float,
        grace_seconds: float = 0,
    ) -> None:
        self.started = started
        self.warmup_seconds = warmup_seconds
        self.window_seconds = window_seconds
        self.grace_clamped = grace_seconds >= window_seconds > 0
        self.grace_seconds = window_seconds / 2 if grace_seconds >= window_seconds else grace_seconds
        self._gone: dict[str, tuple[float, str]] = {}

    def joined(self, name: str) -> None:
        self._gone.pop(name, None)

    def left(self, name: str, reason: str, at: float) -> None:
        if not name:
            return
        if reason in EXPECTED_BACK:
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
            if reason != STOPPED or now - at >= self.grace_seconds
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


# Why mail is not getting to a name. The first two are proven deafness.
NO_MONITOR = "no_monitor"
UNCONFIRMED = "unconfirmed"
ENDED = "ended"
UNKNOWN = "unknown"
# No sign of it for the whole window: reported, but not as an agent that is there.
STALE = "stale"
DEAF = frozenset({NO_MONITOR, UNCONFIRMED})


@dataclass(frozen=True)
class Deaf:
    name: str
    state: str
    waiting: int
    since: str


@dataclass(frozen=True)
class Evidence:
    """What the bus knows about whether a name is still there.

    `live` are names whose agent process is running. `live_complete` False means
    some process could not be checked, so absence from `live` proves nothing.
    """

    connected: Collection[str]
    ended: Collection[str]
    live: Collection[str]
    live_complete: bool
    last_seen: Mapping[str, str]
    seen_since: str


def cannot_receive(
    *, undelivered: Mapping[str, tuple[int, str]], evidence: Evidence,
    unconfirmed_before: str,
) -> tuple[Deaf, ...]:
    """Names with mail that is not getting to them. A connected one counts once
    its oldest message is older than `unconfirmed_before`: a push in flight is
    not a failure."""
    found = []
    for name, (waiting, since) in sorted(undelivered.items()):
        if name not in evidence.connected:
            found.append(Deaf(name, _absent(name, evidence), waiting, since))
        elif since < unconfirmed_before:
            found.append(Deaf(name, UNCONFIRMED, waiting, since))
    return tuple(found)


def _absent(name: str, evidence: Evidence) -> str:
    """A name that is not connected. Nothing is set aside as stale unless every
    process could be checked: when in doubt it stays on its own line."""
    if name in evidence.live:
        return NO_MONITOR
    if evidence.live_complete and evidence.last_seen.get(name, "") < evidence.seen_since:
        return STALE
    return ENDED if name in evidence.ended else UNKNOWN
