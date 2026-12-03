"""Composition root for the message store: the only place that picks an adapter.

One store is active at a time, chosen by `INTERAGENTS_STORE` (default `sqlite`).
A value this build cannot serve is an error, never a quiet fall back to another
store: a typo must not leave the bus writing somewhere nobody expects.
"""

from __future__ import annotations

import os
from bin import shared, snapshots, storage
from bin.ports import LifecycleObserver, MessageStore, SnapshotStore, StoreConfigError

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


def lifecycle_observers() -> tuple[LifecycleObserver, ...]:
    """Who hears about agents coming and going. Nobody yet: the events table
    plugs in here."""
    return ()


def open_snapshots() -> SnapshotStore:
    """Snapshots of the active store, under the data dir."""
    store_kind()  # a misconfigured store must not be snapshotted as if it were SQLite
    return snapshots.SqliteSnapshots(storage.db_path(), shared.data_dir() / "backups")
