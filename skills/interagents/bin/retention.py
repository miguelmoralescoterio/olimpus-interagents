"""Retention use case: one bounded sweep of old history.

Nothing triggers it yet. It reads the settings on every call, so a changed value
applies to the next sweep without restarting the bus.
"""

from __future__ import annotations

from bin.ports import MessageStore, PurgeReport


def sweep(store: MessageStore) -> PurgeReport:
    settings = store.retention_settings()
    return store.purge_older_than(settings.days, settings.batch_limit)
