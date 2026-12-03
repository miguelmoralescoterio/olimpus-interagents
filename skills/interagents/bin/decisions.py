"""The decision inbox: questions waiting for somebody, and how long they waited.

list exit codes:
  0  the list is whole; empty means nothing is pending.
  3  the list is partial: do not read what is missing as not asked.
  1  it could not be read; this says nothing about what is pending.

Nothing here notifies anybody: the inbox records and measures.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_VENV = Path.home() / ".olimpus" / "interagents" / "venv"
_VENV_PY = _VENV / "bin" / "python"
if (not os.environ.get("INTERAGENTS_NO_REEXEC")
        and _VENV_PY.is_file()
        and Path(sys.prefix).resolve() != _VENV.resolve()):
    os.execv(str(_VENV_PY), [str(_VENV_PY), *sys.argv])

_SKILL_DIR = Path(__file__).resolve().parent.parent
if str(_SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(_SKILL_DIR))

import argparse
from datetime import datetime, timezone

from bin import bootstrap, decisionbox, discover, identity, shared

EXIT_UNREADABLE = 1
EXIT_PARTIAL = 3


def _session_name() -> str:
    """The name this process tree is on the bus as, monitor alive or not; empty
    from a plain terminal."""
    state = discover.find_listener_state()
    if state is not None:
        return str(state.get("name") or "")
    who = identity.current()
    return who.name if who else ""


def _identity(claimed: str) -> str:
    """A session on the bus is who it is on it, so it cannot sign as somebody
    else. Only a plain terminal says its name with --by: not knowing who an agent
    is does not make it whoever it says."""
    session = _session_name()
    if not session and not shared.can_see_process_tree():
        raise decisionbox.DecisionError(
            "psutil is missing, so I cannot tell whether this runs inside an agent: "
            "use the bus venv (interagents install-deps)")
    if not session and shared.find_agent_ancestor_pid() > 0:
        raise decisionbox.DecisionError(
            "this runs inside an agent that the bus does not know: connect first, "
            "or use a terminal outside the agent")
    if claimed and session and claimed != session:
        raise decisionbox.DecisionError(f"this session is {session}; act as yourself")
    if not (claimed or session):
        raise decisionbox.DecisionError("no session here: say who you are with --by")
    return session or claimed


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    minutes = int(seconds // 60)
    days, hours = divmod(minutes // 60, 24)
    if days:
        return f"{days}d{hours:02d}h"
    return f"{hours}h{minutes % 60:02d}m" if hours else f"{minutes}m"


def _open_store():
    store = bootstrap.open_decisions()
    if store is None:
        raise decisionbox.DecisionError(
            "no database to use (persistence off, or the bus never ran here)")
    return store


def _record(kind: str, decision_id: str) -> None:
    try:
        store = bootstrap.open_existing_store()
    except Exception:
        # The decision is already stored; the recorder counts the lost event.
        store = None
    try:
        bootstrap.open_event_recorder(store).record(kind, message_id=decision_id)
    finally:
        if store is not None:
            store.close()


def _ask(args: argparse.Namespace) -> int:
    by = _identity(args.by)
    try:
        store = _open_store()
        try:
            decision = decisionbox.ask(
                store, bootstrap.SystemClock(), by=by, question=args.text)
        finally:
            store.close()
    except decisionbox.DecisionError:
        raise
    except Exception as e:
        # A question that was not stored must not look like one never asked.
        bootstrap.open_decision_failure_trace().note(
            error=type(e).__name__, at=datetime.now(tz=timezone.utc).isoformat())
        raise
    _record("decision_asked", decision.id)
    print(f"asked: id={decision.id} by={by}")
    return 0


def _answer(args: argparse.Namespace) -> int:
    by = _identity(args.by)
    store = _open_store()
    try:
        waited = decisionbox.answer(
            store, bootstrap.SystemClock(), decision_id=args.id,
            by=by, answer_text=args.text)
    finally:
        store.close()
    _record("decision_answered", args.id)
    print(f"answered: id={args.id} waited={_duration(waited)}")
    return 0


def _withdraw(args: argparse.Namespace) -> int:
    by = _identity(args.by)
    store = _open_store()
    try:
        decisionbox.withdraw(
            store, bootstrap.SystemClock(), decision_id=args.id, by=by)
    finally:
        store.close()
    print(f"withdrawn: id={args.id}")
    return 0


def _printable(text: str) -> str:
    return shared.sanitize_for_stdout(text)


def _line(row: decisionbox.Row, include_text: bool) -> str:
    d = row.decision
    line = (f"{d.id:<12} {row.state:<9} {d.asked_by:<20} {d.asked_at:<33} "
            f"{_duration(row.waited_s):<7} {d.answered_by or '-'}")
    if include_text:
        line += f"\n    q: {_printable(d.question)}"
        if d.answer:
            line += f"\n    a: {_printable(d.answer)}"
    return line


def _list(args: argparse.Namespace) -> int:
    store = _open_store()
    try:
        rows = decisionbox.listing(store, bootstrap.SystemClock(), include_closed=args.all)
    finally:
        store.close()
    waiting = [r.waited_s for r in rows if r.state == "open" and r.waited_s is not None]
    pending = sum(r.state == "open" for r in rows)
    print(f"open={pending} longest_waiting={_duration(max(waiting)) if waiting else '-'}")
    for row in rows:
        print(_line(row, args.include_text))
    sys.stdout.flush()
    reasons = []
    unreadable = sum(r.waited_s is None for r in rows)
    if unreadable:
        reasons.append(f"{unreadable} rows have times that cannot be read")
    lost = bootstrap.open_decision_failure_trace().read()
    if lost is not None:
        how_many = "an unknown number of" if lost.count is None else lost.count
        reasons.append(
            f"{how_many} questions could not be stored (last {lost.last_at or '?'}); "
            f"once re-asked, delete {bootstrap.open_decision_failure_trace().path}")
    for reason in reasons:
        print(f"PARTIAL: {reason}", file=sys.stderr)
    return EXIT_PARTIAL if reasons else 0


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="decisions", description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run in (("ask", _ask), ("list", _list), ("answer", _answer),
                      ("withdraw", _withdraw)):
        command = commands.add_parser(name, allow_abbrev=False)
        command.set_defaults(run=run)
        if name in ("answer", "withdraw"):
            command.add_argument("id")
        if name != "list":
            command.add_argument("--by", default="", help="who you are")
        if name in ("ask", "answer"):
            command.add_argument("--text", required=True)
        if name == "list":
            command.add_argument("--all", action="store_true", help="closed ones too")
            command.add_argument("--include-text", action="store_true",
                                 help="print questions and answers")
    args = parser.parse_args(argv)
    if getattr(args, "by", "") and not shared.validate_name(args.by):
        parser.error("--by is not an agent name")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    try:
        return args.run(args)
    except decisionbox.DecisionError as e:
        print(f"error: {e}", file=sys.stderr)
    except Exception as e:
        print(f"decisions unavailable: {type(e).__name__}", file=sys.stderr)
    return EXIT_UNREADABLE


if __name__ == "__main__":
    sys.exit(main())
