"""Pure message policy shared by the server and the storage adapters.

No I/O and no persistence: who an agent is, how it receives, and when a pulse
stops being worth delivering. It sits below every adapter so the server can use
it without importing one.
"""

from __future__ import annotations

from datetime import datetime, timedelta

QUEUED_KIND = "queued"
PULSE_PREFIX = "pulse:"


def infer_agent(label: str, name: str = "") -> str:
    for value in (label, name):
        cleaned = (value or "").strip().lower()
        if cleaned in {"claude", "codex", "kiro", "opencode", "cursor", "windsurf"}:
            return cleaned
    return "unknown"


def receive_strategy_for(agent: str) -> str:
    if agent == "claude":
        return "live_monitor"
    if agent in {"codex", "kiro", "cursor", "windsurf"}:
        return "pre_turn_hook"
    if agent == "opencode":
        return "polling_only"
    return "polling_only"


def is_pulse(text: str) -> bool:
    return text.strip().lower().startswith(PULSE_PREFIX)


def pulse_expires_at(text: str, created_at: str, ttl_seconds: float) -> str | None:
    """Expiry of a pulse; None for any other message or when expiry is off."""
    if ttl_seconds <= 0 or not is_pulse(text):
        return None
    return (datetime.fromisoformat(created_at) + timedelta(seconds=ttl_seconds)).isoformat()
