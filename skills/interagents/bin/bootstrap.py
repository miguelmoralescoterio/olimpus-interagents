"""Composition root for the message store: the only place that picks an adapter.

One store is active at a time, chosen by `INTERAGENTS_STORE` (default `sqlite`).
A value this build cannot serve is an error, never a quiet fall back to another
store: a typo must not leave the bus writing somewhere nobody expects.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from bin import (
    failure_trace, recorder, rescue_file, rescuelog, shared, snapshots, storage,
)
from bin.ports import (
    DecisionStore, LifecycleObserver, MessageStore, ProjectMemoryStore, RescueLog,
    SnapshotStore, StoreConfigError,
)

STORE_ENV = "INTERAGENTS_STORE"
DEFAULT_STORE = "sqlite"

ADAPTERS: dict[str, type[storage.SqliteMessageStore]] = {
    "sqlite": storage.SqliteMessageStore,
}


def store_kind() -> str:
    raw = os.environ.get(STORE_ENV)
    kind = DEFAULT_STORE if raw is None or not raw.strip() else raw.strip().lower()
    if kind not in ADAPTERS:
        supported = ", ".join(sorted(ADAPTERS))
        raise StoreConfigError(f"{STORE_ENV}={kind!r} is not supported (supported: {supported})")
    return kind


def open_store(*, force: bool = False) -> MessageStore:
    """The active store. `force` opens it even if runtime persistence is off
    (an explicit export is an inspection, not runtime persistence)."""
    return ADAPTERS[store_kind()].open(force=force)


def open_existing_store() -> MessageStore | None:
    """The active store for a reader (a CLI): None when none is enabled or
    present yet, never a new empty one."""
    return ADAPTERS[store_kind()].open_if_present()


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(tz=timezone.utc)


def open_decisions() -> DecisionStore | None:
    """None when persistence is off or there is no database: a CLI must not make
    an empty one and then report that nothing is pending."""
    store_kind()
    return storage.SqliteDecisions.open_if_present()


def open_project_memory(*, create: bool = False) -> ProjectMemoryStore | None:
    """Open project memory, creating the shared database only for explicit writes."""
    store_kind()
    if create:
        return storage.SqliteProjectMemoryStore.open()
    return storage.SqliteProjectMemoryStore.open_if_present()


def open_decision_failure_trace() -> failure_trace.FileFailureTrace:
    return failure_trace.FileFailureTrace(shared.data_dir() / "decisions.failures.json")


def persistence_expected() -> bool:
    """False when the operator turned persistence off: nothing is recorded then,
    and that is not a loss."""
    return ADAPTERS[store_kind()].enabled()


def open_failure_trace() -> failure_trace.FileFailureTrace:
    return failure_trace.FileFailureTrace(shared.data_dir() / "events.failures.json")


def open_event_recorder(store: MessageStore | None) -> recorder.EventRecorder:
    return recorder.EventRecorder(
        store, open_failure_trace(), expected=persistence_expected(),
    )


def lifecycle_observers(events: recorder.EventRecorder) -> tuple[LifecycleObserver, ...]:
    """Who hears about agents coming and going."""
    return (events,)


def open_rescue_log() -> RescueLog:
    return rescue_file.FileRescueLog(shared.data_dir() / "rescues.jsonl")


def open_rescue_failure_trace() -> failure_trace.FileFailureTrace:
    return failure_trace.FileFailureTrace(shared.data_dir() / "rescues.failures.json")


def open_rescue_recorder() -> rescuelog.RescueRecorder:
    return rescuelog.RescueRecorder(open_rescue_log(), open_rescue_failure_trace())


def open_snapshots() -> SnapshotStore:
    """Snapshots of the active store, under the data dir."""
    store_kind()  # a misconfigured store must not be snapshotted as if it were SQLite
    return snapshots.SqliteSnapshots(storage.db_path(), shared.data_dir() / "backups")
