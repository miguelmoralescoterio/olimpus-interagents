"""Retention use case: one bounded sweep of old history, and when to run the next.

Settings are read on every call, so a changed value applies without restarting
the bus.
"""

from __future__ import annotations

from bin.ports import MessageStore, PurgeReport, RetentionConfigError

DEFAULT_PAUSE_SECONDS = 30 * 60.0


def sweep(store: MessageStore) -> PurgeReport:
    settings = store.retention_settings()
    if settings.interval_minutes < 1:
        raise RetentionConfigError("setting 'purge_interval_minutes' must be at least 1")
    return store.purge_older_than(settings.days, settings.batch_limit)


def sweep_events(store: MessageStore) -> int:
    """One batch of the event log, by its own window: rows removed."""
    settings = store.retention_settings()
    return store.purge_events_older_than(settings.events_days, settings.batch_limit)


def next_pause_seconds(store: MessageStore) -> float:
    """Seconds to wait before the next sweep. A setting that cannot be used falls
    back to the default wait; the sweep itself then says what is wrong."""
    try:
        minutes = store.retention_settings().interval_minutes
    except RetentionConfigError:
        return DEFAULT_PAUSE_SECONDS
    return minutes * 60.0 if minutes >= 1 else DEFAULT_PAUSE_SECONDS
