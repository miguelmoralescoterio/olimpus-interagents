"""What an event may say: identifiers, names, counts and closed codes.

No field takes free text. Message bodies can carry other agents' secrets, so an
event refers to a message by its id and never quotes it. Pure: no I/O.
"""

from __future__ import annotations

import re

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_SESSION = re.compile(r"[A-Za-z0-9._-]{1,64}")
_MESSAGE = re.compile(r"[0-9a-f]{1,32}")

_LEFT_CODES = frozenset(
    {"dropped", "evicted", "server_restart", "stopped", "disconnected", "renamed"}
)
_MESSAGE_CODES = frozenset({"direct", "broadcast", "queued"})

# kind -> (fields it must carry, codes it may carry)
KINDS: dict[str, tuple[tuple[str, ...], frozenset]] = {
    "server_started": ((), frozenset()),
    "server_stopped": ((), frozenset()),
    "agent_connected": (("agent", "session_id"), frozenset()),
    "agent_reconnected": (("agent", "session_id"), frozenset()),
    "agent_left": (("agent", "session_id", "code"), _LEFT_CODES),
    "message_queued": (("agent", "message_id"), frozenset()),
    "persist_failed": (("message_id", "code"), _MESSAGE_CODES),
    "delivery_failed": (("agent", "message_id"), frozenset()),
    "pulses_expired": (("count",), frozenset()),
    # `message_id` holds the decision id. Never who or what: the question is free
    # text an agent wrote and may quote somebody's secret.
    "session_ended": (("agent", "session_id"), frozenset()),
    "decision_asked": (("message_id",), frozenset()),
    "decision_answered": (("message_id",), frozenset()),
    # The retention trail. `purge_deleted` is written in the transaction that
    # deletes; the others close a cycle and say how it ended. `count` may be 0:
    # with code `ok` that is a measured zero.
    "purge_deleted": (("detail", "cutoff"), frozenset()),
}

PURGE_OK = "ok"
PURGE_FAILED = "failed"
PURGE_SKIPPED = "skipped"
PURGE_DISABLED = "disabled"
PURGE_INTERRUPTED = "interrupted"
_CYCLE_CODES = frozenset(
    {PURGE_OK, PURGE_FAILED, PURGE_SKIPPED, PURGE_DISABLED, PURGE_INTERRUPTED}
)
for _kind in ("history_purge", "event_purge", "manual_purge"):
    KINDS[_kind] = (("code",), _CYCLE_CODES)  # the one place their codes are set
SWEEP_STARTED = "started"
# What the sweep of `clients/` reports: removed per type, then what it kept.
CLIENT_COUNTS = ("cursor", "lock", "session", "identity", "kept", "unverifiable",
                 "reused", "failed")
KINDS["clients_sweep"] = (("code", "detail"), frozenset({SWEEP_STARTED, PURGE_OK, PURGE_FAILED}))
# For these a count of 0 is a measured result.
PURGE_KINDS = frozenset(
    {"purge_deleted", "history_purge", "event_purge", "manual_purge", "clients_sweep"})

HISTORY_TABLES = ("messages", "message_deliveries", "inbox", "sessions")
_TABLE = "|".join((*HISTORY_TABLES, "events", *CLIENT_COUNTS))
_DETAIL = re.compile(rf"(?:{_TABLE})=\d{{1,12}}(?:,(?:{_TABLE})=\d{{1,12}})*")
_CUTOFF = re.compile(r"\d{4}-\d\d-\d\d(?:T[0-9:.]+(?:\+\d\d:\d\d)?)?")


def table_counts(tables: tuple[str, ...], counts: dict[str, int]) -> str:
    """`table=rows` for every one of `tables`, zeros included."""
    return ",".join(f"{table}={counts.get(table, 0)}" for table in tables)


class InvalidEvent(ValueError):
    """The event is not one this build knows how to record. The message names
    the field, never its value."""


def validate(
    *, kind: str, agent: str, session_id: str, message_id: str, count: int, code: str,
    detail: str = "", cutoff: str = "",
) -> None:
    if kind not in KINDS:
        raise InvalidEvent("unknown kind")
    required, codes = KINDS[kind]
    values = {
        "agent": agent, "session_id": session_id, "message_id": message_id,
        "count": count, "code": code, "detail": detail, "cutoff": cutoff,
    }
    for field in required:
        if not values[field]:
            raise InvalidEvent(f"{kind} needs {field}")
    for field, pattern in (
        ("agent", _NAME), ("session_id", _SESSION), ("message_id", _MESSAGE),
        ("detail", _DETAIL), ("cutoff", _CUTOFF),
    ):
        if values[field] and not pattern.fullmatch(values[field]):
            raise InvalidEvent(f"{field} is not an identifier")
    if code and code not in codes:
        raise InvalidEvent(f"code is not one of the codes of {kind}")
    if not isinstance(count, int) or count < 0:
        raise InvalidEvent("count must be a non-negative integer")
