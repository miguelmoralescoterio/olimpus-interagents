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
}


class InvalidEvent(ValueError):
    """The event is not one this build knows how to record. The message names
    the field, never its value."""


def validate(
    *, kind: str, agent: str, session_id: str, message_id: str, count: int, code: str,
) -> None:
    if kind not in KINDS:
        raise InvalidEvent("unknown kind")
    required, codes = KINDS[kind]
    values = {
        "agent": agent, "session_id": session_id, "message_id": message_id,
        "count": count, "code": code,
    }
    for field in required:
        if not values[field]:
            raise InvalidEvent(f"{kind} needs {field}")
    for field, pattern in (("agent", _NAME), ("session_id", _SESSION), ("message_id", _MESSAGE)):
        if values[field] and not pattern.fullmatch(values[field]):
            raise InvalidEvent(f"{field} is not an identifier")
    if code and code not in codes:
        raise InvalidEvent(f"code is not one of the codes of {kind}")
    if not isinstance(count, int) or count < 0:
        raise InvalidEvent("count must be a non-negative integer")
