"""Compaction use case: a manual VACUUM that does not leave the disk full.

Snapshots are copy-on-write clones. A VACUUM rewrites every page, so the clones
taken before it stop sharing anything with the live database and keep the old
copy alive. They are dropped once a snapshot of the compacted database is
verified, and never before.
"""

from __future__ import annotations

from dataclasses import dataclass

from bin.ports import MessageStore, SnapshotStore

# The rewrite goes to a temporary copy and then through the WAL.
FREE_SPACE_FACTOR = 2


class CompactionError(RuntimeError):
    """Compaction did not complete; no snapshot was removed."""


@dataclass(frozen=True)
class CompactionReport:
    bytes_before: int
    bytes_after: int
    snapshot: str
    dropped: int


def _verified_snapshot(snapshots: SnapshotStore, stamp: str, when: str) -> str:
    name = snapshots.take(stamp)
    if not snapshots.verify(name):
        raise CompactionError(f"the snapshot taken {when} the VACUUM did not verify: {name}")
    return name


def compact(
    store: MessageStore, snapshots: SnapshotStore, *,
    free_bytes: int, stamp_before: str, stamp_after: str,
) -> CompactionReport:
    before = store.size_bytes()
    needed = before * FREE_SPACE_FACTOR
    if free_bytes < needed:
        raise CompactionError(f"not enough free disk: {free_bytes} bytes, need {needed}")
    _verified_snapshot(snapshots, stamp_before, "before")
    store.vacuum()
    keep = _verified_snapshot(snapshots, stamp_after, "after")
    stale = [name for name in snapshots.names() if name != keep]
    for name in stale:
        snapshots.remove(name)
    return CompactionReport(before, store.size_bytes(), keep, len(stale))
