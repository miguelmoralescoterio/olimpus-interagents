"""Storage port: what the bus server needs from a message store.

The server owns the bus semantics (who gets what, when); the store only keeps
and returns state. Adapters implement this protocol (`storage.SqliteMessageStore`
today); the one active adapter is chosen in `bootstrap`, never in the server.

Rows come back as plain mappings so no adapter's row type leaks through.
"""

from __future__ import annotations

from typing import Iterable, Mapping, Protocol


class StoreConfigError(ValueError):
    """The configured store cannot be used; the server must not start without it."""


class MessageStore(Protocol):
    def close(self) -> None: ...

    def mark_stale_sessions(self, *, checked_at: str, grace_seconds: float) -> int: ...

    def purge_expired(self, *, now: str, retention_days: float) -> dict[str, int]: ...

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

    def mark_session_disconnected(self, *, session_id: str, disconnected_at: str) -> None: ...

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

    def catch_up_direct(self, *, session_id: str, name: str, since: str | None = None) -> int: ...

    def latest_session_for_name(self, *, name: str) -> str | None: ...

    def pending_replay_for_session(
        self, *, session_id: str, now: str, since: str = "", limit: int = 100,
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
