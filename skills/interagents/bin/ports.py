"""Storage port: what the bus server needs from a message store.

The server owns the bus semantics (who gets what, when); the store only keeps
and returns state. Adapters implement this protocol (`storage.SqliteMessageStore`
today); the one active adapter is chosen in `bootstrap`, never in the server.

Rows come back as plain mappings so no adapter's row type leaks through.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping, Protocol


class StoreConfigError(ValueError):
    """The configured store cannot be used; the server must not start without it."""


class RetentionConfigError(ValueError):
    """A retention setting cannot be understood; nothing may be deleted."""


class SnapshotError(RuntimeError):
    """No snapshot of the store was written."""


class SnapshotStore(Protocol):
    """Point-in-time copies of the store. Only a verified one counts as good."""

    def take(self, stamp: str) -> str: ...

    def names(self) -> list[str]: ...

    def is_verified(self, name: str) -> bool: ...

    def verify(self, name: str) -> bool: ...

    def remove(self, name: str) -> None: ...


@dataclass(frozen=True)
class RetentionSettings:
    days: int
    batch_limit: int
    interval_minutes: int = 30
    events_days: int = 180


@dataclass(frozen=True)
class PurgeReport:
    """Counts of one retention batch, never message content.

    `deleted` is rows removed (all tables, never above the batch limit) and
    `remaining` the rows still eligible once the batch finished, counted no
    further than the batch limit (`remaining_capped`: there may be more). The two message
    counters never overlap: `purged_undelivered` reached no process at all;
    `purged_unread` reached one but nothing ever marked it read.
    """

    deleted: int = 0
    purged_unread: int = 0
    purged_undelivered: int = 0
    remaining: int = 0
    took_ms: int = 0
    older_than_days: int = 0
    remaining_capped: bool = False
    # Rows removed per table, and the age boundary used. Empty: nothing was measured.
    tables: tuple[tuple[str, int], ...] = ()
    cutoff: str = ""


@dataclass(frozen=True)
class LifecycleEvent:
    """An agent's connection changed. `kind` is connected, reconnected (the name
    was already known) or left; `reason` is set for left."""

    kind: str
    name: str
    session_id: str
    at: str
    reason: str = ""


class LifecycleObserver(Protocol):
    """Told about every agent that comes or goes. In-process only: it runs on the
    server's loop, so it must be quick and may not start processes."""

    def on_lifecycle(self, event: LifecycleEvent) -> None: ...


@dataclass(frozen=True)
class EventRecord:
    """One durable fact about the bus. No field takes free text."""

    kind: str
    at: str
    agent: str = ""
    session_id: str = ""
    message_id: str = ""
    count: int = 0
    code: str = ""
    detail: str = ""
    cutoff: str = ""


@dataclass(frozen=True)
class LostEvents:
    """Events that could not be written. `count` None: the trace is unreadable."""

    count: int | None
    last_at: str
    last_error: str


class FailureTrace(Protocol):
    def note(self, *, error: str, at: str) -> None: ...

    def read(self) -> LostEvents | None: ...


@dataclass(frozen=True)
class RescueEntry:
    """One thing that fell, came back or was done by hand. No free text."""

    at: str
    kind: str
    code: str = ""
    agent: str = ""
    count: int = 0


@dataclass(frozen=True)
class RescueRecords:
    """`damaged` counts lines that could not be understood."""

    entries: tuple[RescueEntry, ...]
    damaged: int = 0


class RescueLogUnreadable(RuntimeError):
    """The registry could not be read. This is never the same as it being empty."""


class RescueLogMissing(RescueLogUnreadable):
    """There is no registry yet."""


class RescueLog(Protocol):
    def append(self, entry: RescueEntry) -> None: ...

    def read(self) -> RescueRecords: ...


class Clock(Protocol):
    def now(self) -> datetime: ...


@dataclass(frozen=True)
class Decision:
    """A question waiting for somebody else. Timestamps are ISO-8601 with zone;
    empty means it has not happened."""

    id: str
    asked_by: str
    question: str
    asked_at: str
    answered_by: str = ""
    answer: str = ""
    answered_at: str = ""
    withdrawn_by: str = ""
    withdrawn_at: str = ""


class DecisionStore(Protocol):
    def add_decision(self, decision: Decision) -> None: ...

    def get_decision(self, decision_id: str) -> Decision | None: ...

    def decisions(self, *, include_closed: bool) -> list[Decision]: ...

    def answer_decision(self, decision_id: str, *, by: str, answer: str, at: str) -> bool:
        """False when it is not open: an answer is never overwritten."""
        ...

    def withdraw_decision(self, decision_id: str, *, by: str, at: str) -> bool: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class ProjectMemoryEntry:
    """One immutable revision of a project-memory section."""

    project_id: str
    section: str
    revision: int
    content: str
    author: str
    created_at: str


class ProjectMemoryConflict(RuntimeError):
    """A section changed since the caller read its expected revision."""

    def __init__(self, expected_revision: int, actual_revision: int) -> None:
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"stale project-memory revision: expected {expected_revision}, "
            f"current {actual_revision}"
        )


class ProjectMemoryStore(Protocol):
    """Persistent revisions for explicitly managed project context."""

    def current(self, project_id: str, section: str) -> ProjectMemoryEntry | None: ...

    def sections(self, project_id: str) -> list[ProjectMemoryEntry]: ...

    def history(
        self, project_id: str, section: str, limit: int,
    ) -> list[ProjectMemoryEntry]: ...

    def save(
        self,
        *,
        project_id: str,
        section: str,
        content: str,
        author: str,
        expected_revision: int,
        changed_at: str,
    ) -> ProjectMemoryEntry: ...

    def close(self) -> None: ...


class MessageStore(Protocol):
    def mark_session_ended(self, *, name: str, session_id: str, at: str) -> bool: ...

    def ended_agents(self) -> set[str]:
        """Names whose current session said it was over."""
        ...

    def agents_last_seen(self) -> dict[str, str]:
        """name -> last time it connected, left or ended its session."""
        ...

    def undelivered_by_name(self, *, now: str, since: str) -> dict[str, tuple[int, str]]:
        """name -> (filed and never received, oldest accepted time)."""
        ...

    def expired_unnotified(self, *, name: str, now: str) -> int:
        """Lapsed unreceived directs the recipient was not told about."""
        ...

    def mark_expired_notified(self, *, name: str, now: str) -> int: ...

    def past_ttl_owed(self, *, now: str) -> int:
        """Never received and held back only by the age limit."""
        ...

    def close(self) -> None: ...

    def record_event(self, event: EventRecord) -> None: ...

    def recent_events(self, *, limit: int) -> list[EventRecord]: ...

    def agent_joined(self, *, name: str, label: str, session_id: str, at: str) -> bool: ...

    def agent_left(self, *, name: str, session_id: str, at: str, reason: str) -> bool: ...

    def agent_spoke(self, *, name: str, at: str) -> None: ...

    def close_orphaned_agents(self, *, at: str, reason: str) -> int: ...

    def departed_agents(self, *, since: str) -> list[Mapping[str, object]]: ...

    def unanswered_for_agent(self, *, name: str, now: str) -> tuple[int, str | None]: ...

    def mark_stale_sessions(self, *, checked_at: str, grace_seconds: float) -> int: ...

    def retention_settings(self) -> RetentionSettings: ...

    def purge_events_older_than(self, days: int, limit: int) -> int: ...

    def count_pending_deliveries(self, since: str, before: str) -> int: ...

    def purge_pending_deliveries(self, since: str, before: str, limit: int) -> int: ...

    def size_bytes(self) -> int: ...

    def vacuum(self) -> None: ...

    def purge_older_than(self, days: int, limit: int) -> PurgeReport: ...

    def expire_undelivered(self, *, now: str, name: str | None = None) -> list[str]: ...

    def upsert_session(
        self,
        *,
        session_id: str,
        name: str,
        label: str,
        cwd: str,
        pid: int,
        connected_at: str,
        parent_pid: int = 0,
        container_pid: int = 0,
        container_kind: str = "unknown",
        container_title: str = "",
        last_seen_at: str | None = None,
    ) -> None: ...

    def mark_session_disconnected(
        self, *, session_id: str, disconnected_at: str, disconnected_by: str | None = None,
    ) -> bool: ...

    def touch_session(self, *, session_id: str, seen_at: str) -> bool: ...

    def store_message(
        self,
        *,
        message_id: str,
        kind: str,
        from_session_id: str,
        from_name: str,
        from_agent: str | None,
        text: str,
        created_at: str,
        recipients: Iterable[str],
        to_session_id: str = "",
        to_name: str = "",
        thread_id: str | None = None,
        in_reply_to_message_id: str | None = None,
        expires_at: str | None = None,
    ) -> None: ...

    def catch_up_broadcasts(self, *, session_id: str, since: str) -> int: ...

    def backfill_inbox(self, *, since: str = "") -> int: ...

    def latest_session_for_name(self, *, name: str) -> str | None: ...

    def pending_replay_for_agent(
        self, *, name: str, session_id: str, now: str, since: str = "", limit: int = 100,
    ) -> list[Mapping[str, object]]: ...

    def mark_delivered(self, *, message_id: str, session_id: str, delivered_at: str) -> bool: ...

    def mark_read(self, *, message_id: str, session_id: str, read_at: str) -> bool: ...

    def ack_delivery(self, *, message_id: str, session_id: str, acked_at: str) -> bool: ...

    def mark_disposition(
        self,
        *,
        message_id: str,
        session_id: str,
        disposition: str,
        changed_at: str,
        reply_message_id: str | None = None,
        failure_reason: str | None = None,
    ) -> bool: ...

    def pending_inbox(
        self, *, session_id: str, name: str, now: str, limit: int = 50,
    ) -> list[Mapping[str, object]]: ...

    def inbox_for_name(
        self, *, name: str, now: str, limit: int = 100,
    ) -> list[Mapping[str, object]]: ...

    def get_message(self, *, message_id: str) -> Mapping[str, object] | None: ...

    def export_state(
        self, *, table: str = "all", limit: int = 1000, include_text: bool = False,
    ) -> Mapping[str, object]: ...

    def apply_reply_disposition(
        self,
        *,
        original_message_id: str,
        replying_session_id: str,
        reply_message_id: str,
        reply_text: str,
        changed_at: str,
    ) -> str | None: ...
