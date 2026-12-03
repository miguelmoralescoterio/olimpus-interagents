"""Rescue registry use case: what to note and what a report may claim.

A rescue count that fails downwards would certify a quiet week that was not one,
so whatever is unknown is said out loud and never counted as zero.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from bin.ports import (
    FailureTrace, LostEvents, RescueEntry, RescueLog, RescueLogMissing,
    RescueLogUnreadable, RescueRecords,
)

log = logging.getLogger("interagents.rescues")

MANUAL_ACTIONS = (
    "killed-process", "restarted-server", "restored-snapshot", "disconnected-agent", "other",
)


class RescueRecorder:
    def __init__(self, registry: RescueLog, failures: FailureTrace) -> None:
        self._registry = registry
        self._failures = failures

    def note(self, kind: str, *, code: str = "", agent: str = "", count: int = 0) -> bool:
        """Never raises. False when the entry was lost, which is then counted."""
        at = datetime.now(tz=timezone.utc).isoformat()
        try:
            self._registry.append(
                RescueEntry(at=at, kind=kind, code=code, agent=agent, count=count))
        except Exception as e:
            log.warning("rescue entry %s not recorded: %s", kind, type(e).__name__)
            self._failures.note(error=type(e).__name__, at=at)
            return False
        return True

    def server_started(self) -> None:
        self.note("server_started", code=self._previous_run())

    def _previous_run(self) -> str:
        """How the run before this one ended: a start with no stop after it died."""
        try:
            entries = self._registry.read().entries
        except RescueLogMissing:
            return "first"
        except RescueLogUnreadable:
            return "unknown"
        for entry in reversed(entries):
            if entry.kind == "server_stopped":
                return "clean"
            if entry.kind == "server_started":
                return "unclean"
        return "first"


@dataclass(frozen=True)
class Summary:
    manual: int
    outages: int
    crashes: int
    restarts: int
    entries: tuple[RescueEntry, ...]


def summarize(records: RescueRecords, since: str) -> Summary:
    window = tuple(e for e in records.entries if e.at >= since)
    starts = [e.code for e in window if e.kind == "server_started"]
    return Summary(
        manual=sum(e.kind == "manual" for e in window),
        outages=sum(e.kind == "server_down" for e in window),
        # A start whose predecessor is unknown counts as a crash: never fewer.
        crashes=sum(code in ("unclean", "unknown") for code in starts),
        restarts=starts.count("clean"),
        entries=window,
    )


def outcome(entries: tuple[RescueEntry, ...], down: int) -> str:
    """What happened after the outage at `entries[down]`."""
    manual = False
    for entry in entries[down + 1:]:
        manual = manual or entry.kind == "manual"
        if entry.kind in ("server_up", "server_started"):
            how = "after a manual action" if manual else "no manual action noted before it"
            return f"back at {entry.at}, {how}"
    return "not seen back"


def blind_spots(
    records: RescueRecords, since: str, *, lost: LostEvents | None,
    last_pass_at: float | None, now: float, stale_after_s: float,
) -> list[str]:
    """Why the report may be missing something; empty when nothing is known to."""
    reasons = []
    opened = min((e.at for e in records.entries if e.kind == "opened"), default=None)
    if opened is None or opened > since:
        reasons.append(f"the registry only covers since {opened or 'an unknown moment'}")
    if records.damaged:
        reasons.append(f"{records.damaged} damaged lines in the registry")
    if lost is not None and (not lost.last_at or lost.last_at >= since):
        reasons.append("entries could not be written")
    if last_pass_at is None:
        reasons.append("no watchdog pass is on record")
    elif now - last_pass_at > stale_after_s:
        reasons.append(f"the watchdog has not run for {round(now - last_pass_at)} s")
    return reasons
