"""Records what happens on the bus as durable events.

Failure direction: the bus keeps running and the event is lost, but the loss is
counted outside the database, where `events` reports it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from bin.ports import EventRecord, FailureTrace, LifecycleEvent, MessageStore

log = logging.getLogger("interagents.events")

_LIFECYCLE = {
    "connected": "agent_connected",
    "reconnected": "agent_reconnected",
    "left": "agent_left",
}


class EventRecorder:
    def __init__(
        self, store: MessageStore | None, failures: FailureTrace, *, expected: bool = True,
    ) -> None:
        self._store = store
        self._failures = failures
        self._expected = expected

    def record(self, kind: str, **fields) -> None:
        """Never raises: recording must not break what it records."""
        if not self._expected:
            return
        at = datetime.now(tz=timezone.utc).isoformat()
        error = "StoreUnavailable"
        if self._store is not None:
            try:
                self._store.record_event(EventRecord(kind=kind, at=at, **fields))
                return
            except Exception as e:
                error = type(e).__name__
        log.warning("event %s not recorded: %s", kind, error)
        self._failures.note(error=error, at=at)

    def on_lifecycle(self, event: LifecycleEvent) -> None:
        self.record(
            _LIFECYCLE[event.kind], agent=event.name, session_id=event.session_id,
            code=event.reason,
        )
