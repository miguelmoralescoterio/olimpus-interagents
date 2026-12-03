"""Decision inbox use case: ask, answer once, and measure how long it waited.

A question is answered by somebody else, and only once: a second answer would
move the timestamp the waiting time is measured from.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime

from bin.ports import Clock, Decision, DecisionStore

MAX_TEXT = 4000
# The bus renames a duplicate `luffy` to `luffy-2`: it is still the same asker.
_SUFFIX = re.compile(r"-\d+$")


class DecisionError(ValueError):
    """The operation is refused. The message never quotes a question."""


def _same_agent(one: str, other: str) -> bool:
    return _SUFFIX.sub("", one) == _SUFFIX.sub("", other)


def _text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_TEXT:
        raise DecisionError(f"the text must have 1 to {MAX_TEXT} characters")
    return cleaned


def ask(store: DecisionStore, clock: Clock, *, by: str, question: str) -> Decision:
    decision = Decision(
        id=uuid.uuid4().hex[:12], asked_by=by, question=_text(question),
        asked_at=clock.now().isoformat(),
    )
    store.add_decision(decision)
    return decision


def _open_decision(store: DecisionStore, decision_id: str) -> Decision:
    decision = store.get_decision(decision_id)
    if decision is None:
        raise DecisionError("no decision with that id")
    if decision.answered_at:
        raise DecisionError(f"already answered by {decision.answered_by}")
    if decision.withdrawn_at:
        raise DecisionError(f"already withdrawn by {decision.withdrawn_by}")
    return decision


def answer(
    store: DecisionStore, clock: Clock, *, decision_id: str, by: str, answer_text: str,
) -> float:
    """Returns the seconds the question waited."""
    decision = _open_decision(store, decision_id)
    if _same_agent(by, decision.asked_by):
        raise DecisionError("an agent cannot answer its own question")
    at = clock.now()
    if not store.answer_decision(
        decision_id, by=by, answer=_text(answer_text), at=at.isoformat(),
    ):
        raise DecisionError("it was closed meanwhile")
    return _seconds(decision.asked_at, at)


def withdraw(store: DecisionStore, clock: Clock, *, decision_id: str, by: str) -> None:
    """Only the asker withdraws: anybody else could make a pending one vanish."""
    decision = _open_decision(store, decision_id)
    if not _same_agent(by, decision.asked_by):
        raise DecisionError(f"only {decision.asked_by} can withdraw it")
    if not store.withdraw_decision(decision_id, by=by, at=clock.now().isoformat()):
        raise DecisionError("it was closed meanwhile")


def _seconds(since: str, until: datetime) -> float:
    return (until - datetime.fromisoformat(since)).total_seconds()


@dataclass(frozen=True)
class Row:
    decision: Decision
    state: str  # open | answered | withdrawn
    waited_s: float | None  # None: its timestamps cannot be read


def _row(decision: Decision, now: datetime) -> Row:
    state, until = "open", None
    if decision.answered_at:
        state, until = "answered", decision.answered_at
    elif decision.withdrawn_at:
        state, until = "withdrawn", decision.withdrawn_at
    try:
        end = now if until is None else datetime.fromisoformat(until)
        waited = _seconds(decision.asked_at, end)
    except (ValueError, TypeError):
        waited = None
    return Row(decision, state, waited)


def listing(store: DecisionStore, clock: Clock, *, include_closed: bool) -> list[Row]:
    """Oldest first. A row whose times cannot be read is still listed."""
    now = clock.now()
    return [_row(d, now) for d in store.decisions(include_closed=include_closed)]
