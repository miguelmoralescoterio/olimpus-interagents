"""Composition root for the message store: the only place that picks an adapter.

One store is active at a time, chosen by `INTERAGENTS_STORE` (default `sqlite`).
A value this build cannot serve is an error, never a quiet fall back to another
store: a typo must not leave the bus writing somewhere nobody expects.
"""

from __future__ import annotations

import os
from typing import Callable

from bin import storage
from bin.ports import MessageStore, StoreConfigError

STORE_ENV = "INTERAGENTS_STORE"
DEFAULT_STORE = "sqlite"

ADAPTERS: dict[str, Callable[[], MessageStore]] = {
    "sqlite": storage.SqliteMessageStore.open,
}


def store_kind() -> str:
    raw = os.environ.get(STORE_ENV)
    kind = DEFAULT_STORE if raw is None or not raw.strip() else raw.strip().lower()
    if kind not in ADAPTERS:
        supported = ", ".join(sorted(ADAPTERS))
        raise StoreConfigError(f"{STORE_ENV}={kind!r} is not supported (supported: {supported})")
    return kind


def open_store() -> MessageStore:
    return ADAPTERS[store_kind()]()
