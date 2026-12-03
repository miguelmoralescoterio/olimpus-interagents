"""Retention use case: one bounded sweep of old history, and when to run the next.

Settings are read on every call, so a changed value applies without restarting
the bus.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

from bin.ports import MessageStore, PurgeReport, RetentionConfigError

DEFAULT_PAUSE_SECONDS = 30 * 60.0
# A sweep runs where the bus serves, so it deletes in slices and the caller
# serves between them: 5000 rows at once block for seconds, 500 for ~0.2 s.
SLICE_ROWS = 500


def sweep_slices(store: MessageStore) -> Iterator[PurgeReport]:
    """One sweep, at most `batch_limit` rows, one committed slice at a time."""
    settings = store.retention_settings()
    if settings.interval_minutes < 1:
        raise RetentionConfigError("setting 'purge_interval_minutes' must be at least 1")
    left = settings.batch_limit
    while True:
        report = store.purge_older_than(settings.days, min(SLICE_ROWS, left))
        yield report
        left -= report.deleted
        # A single row left is below what a slice needs to make progress.
        if not report.deleted or not report.remaining or left < 2:
            return


def merge(reports: list[PurgeReport]) -> PurgeReport:
    """The slices of one sweep as one report; what is left is the last word."""
    last = reports[-1]
    tables: Counter = Counter()
    for report in reports:
        tables.update(dict(report.tables))
    return PurgeReport(
        tables=tuple(tables.items()),
        cutoff=last.cutoff,
        deleted=sum(r.deleted for r in reports),
        purged_unread=sum(r.purged_unread for r in reports),
        purged_undelivered=sum(r.purged_undelivered for r in reports),
        remaining=last.remaining,
        took_ms=sum(r.took_ms for r in reports),
        older_than_days=last.older_than_days,
        remaining_capped=last.remaining_capped,
    )


def sweep(store: MessageStore) -> PurgeReport:
    return merge(list(sweep_slices(store)))


def sweep_events(store: MessageStore) -> int:
    """One batch of the event log, by its own window: rows removed."""
    settings = store.retention_settings()
    return store.purge_events_older_than(settings.events_days, settings.batch_limit)


def events_cutoff(store: MessageStore) -> str:
    """The age boundary of the event log. Empty: its retention is off."""
    days = store.retention_settings().events_days
    if days <= 0:
        return ""
    return (datetime.now(tz=timezone.utc) - timedelta(days=days)).isoformat()


def next_pause_seconds(store: MessageStore) -> float:
    """Seconds to wait before the next sweep. A setting that cannot be used falls
    back to the default wait; the sweep itself then says what is wrong."""
    try:
        minutes = store.retention_settings().interval_minutes
    except RetentionConfigError:
        return DEFAULT_PAUSE_SECONDS
    return minutes * 60.0 if minutes >= 1 else DEFAULT_PAUSE_SECONDS
