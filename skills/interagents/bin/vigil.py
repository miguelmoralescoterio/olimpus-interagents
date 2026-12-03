"""Watchdog use case: one pass that watches the server and keeps snapshots.

It records what changed and nothing else: restarting a dead server is the
supervisor's job. A snapshot counts as good only after it was verified.
"""

from __future__ import annotations

from dataclasses import dataclass

from bin.ports import SnapshotError, SnapshotStore

FAILURES = frozenset({
    "server_down", "backup_failed", "backup_corrupt", "verified_backup_stale",
})


@dataclass(frozen=True)
class Probe:
    up: bool
    pid: int | None = None


@dataclass(frozen=True)
class Policy:
    verify_every_s: float
    stale_after_s: float
    keep: int


def restore_window_s(verify_every_s: float, pass_interval_s: float) -> float:
    """Worst age of the newest verified snapshot while passes and checks succeed.

    Only a verified snapshot is restored, and one is verified per period, on the
    first pass after it: the writes since then are what a restore loses.
    """
    return verify_every_s + pass_interval_s


def server_events(previous: dict, probe: Probe) -> list[dict]:
    """A restart between two passes shows only as a new pid, so compare it."""
    was_up = previous.get("up")
    if not probe.up:
        return [] if was_up is False else [{"event": "server_down"}]
    if was_up is False:
        return [{"event": "server_up", "pid": probe.pid}]
    old = previous.get("pid")
    if was_up and old != probe.pid:
        return [{"event": "server_restarted", "pid": probe.pid, "previous_pid": old}]
    return []


def _take(snapshots: SnapshotStore, stamp: str, state: dict) -> list[dict]:
    try:
        name = snapshots.take(stamp)
    except SnapshotError as e:
        state["backup_ok"] = False
        return [{"event": "backup_failed", "reason": str(e)}]
    state.update(backup_ok=True, last_backup=name)
    return []


def _verify_newest(
    snapshots: SnapshotStore, state: dict, now: float, policy: Policy,
) -> list[dict]:
    names = snapshots.names()
    checked_at = state.get("verified_at")
    due = checked_at is None or now - checked_at >= policy.verify_every_s
    if not names or not due or snapshots.is_verified(names[-1]):
        return []
    if not snapshots.verify(names[-1]):
        # `verified_at` stays: the next pass checks the next snapshot.
        return [{"event": "backup_corrupt", "name": names[-1]}]
    state.update(verified_at=now, last_verified=names[-1])
    return [{"event": "backup_verified", "name": names[-1]}]


def _staleness(
    snapshots: SnapshotStore, state: dict, now: float, policy: Policy,
) -> list[dict]:
    """A verified snapshot that stops being renewed must not pass for a backup.

    Reported when it becomes stale; `stale` stays in the state until it is not.
    """
    exists = any(snapshots.is_verified(name) for name in snapshots.names())
    verified_at = state.get("verified_at")
    # Before the first verification, the age counts from the first pass.
    age = now - (state["first_pass_at"] if verified_at is None else verified_at)
    lost = verified_at is not None and not exists
    was_stale = state.get("stale", False)
    state["stale"] = lost or age > policy.stale_after_s
    if not state["stale"] or was_stale:
        return []
    return [{"event": "verified_backup_stale", "age_s": round(age),
             "last_verified": state.get("last_verified") if exists else None}]


def _prune(snapshots: SnapshotStore, keep: int) -> None:
    """Keep the newest `keep`, and the newest verified one however old."""
    names = snapshots.names()
    kept = set(names[-keep:])
    kept.update([n for n in names if snapshots.is_verified(n)][-1:])
    for name in names:
        if name not in kept:
            snapshots.remove(name)


def run_once(
    *, previous: dict, probe: Probe, snapshots: SnapshotStore,
    now: float, stamp: str, policy: Policy,
) -> tuple[dict, list[dict]]:
    """Return the new state and the events of this pass."""
    state = dict(previous, up=probe.up, pid=probe.pid, checked_at=now)
    state.setdefault("first_pass_at", now)
    events = server_events(previous, probe)
    events += _take(snapshots, stamp, state)
    events += _verify_newest(snapshots, state, now, policy)
    _prune(snapshots, policy.keep)
    events += _staleness(snapshots, state, now, policy)
    return state, events
