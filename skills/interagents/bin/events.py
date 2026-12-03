"""Show the latest bus events: ids, names, counts and codes, never message text."""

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

from bin import bootstrap
from bin.eventschema import PURGE_KINDS
from bin.ports import EventRecord, LostEvents

DEFAULT_LIMIT = 20
MAX_LIMIT = 1000
# Events that should be listed are not there. Same code as a partial `list`.
EXIT_INCOMPLETE = 3


def _limit(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"must be between 1 and {MAX_LIMIT}")
    return value


def _line(event: EventRecord) -> str:
    return (
        f"{event.at:<33} {event.kind:<18} {event.agent or '-':<24} "
        f"{event.code or '-':<14} {event.message_id or '-':<10} "
        f"{event.session_id[:8] or '-':<8} {_count(event)}"
        + (f" {event.detail}" if event.detail else "")
        + (f" cutoff={event.cutoff}" if event.cutoff else "")
    )


def _count(event: EventRecord) -> str:
    # For a purge, 0 is a result and has to read as one.
    return str(event.count) if event.count or event.kind in PURGE_KINDS else "-"


def _missing_from_the_window(
    lost: LostEvents | None, shown: list[EventRecord], has_more: bool,
) -> bool:
    """A loss older than the oldest event shown is outside what was asked for."""
    if lost is None:
        return False
    return lost.count is None or not has_more or not shown or lost.last_at >= shown[0].at


def _read(limit: int) -> tuple[list[EventRecord], bool]:
    """The latest `limit` events, oldest first, and whether older ones exist."""
    store = bootstrap.open_existing_store()
    if store is None:
        return [], False
    try:
        # One extra row answers "is there more" without counting the table.
        rows = store.recent_events(limit=limit + 1)
    finally:
        store.close()
    return list(reversed(rows[:limit])), len(rows) > limit


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--limit", type=_limit, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    try:
        if not bootstrap.persistence_expected():
            print("persistencia desactivada: no se registran eventos", file=sys.stderr)
            return 0
        shown, has_more = _read(args.limit)
    except Exception as e:
        print(f"events unavailable: {type(e).__name__}", file=sys.stderr)
        return 1
    print(f"{'AT':<33} {'KIND':<18} {'AGENT':<24} {'CODE':<14} {'MSG':<10} {'SESSION':<8} COUNT")
    for event in shown:
        print(_line(event))
    sys.stdout.flush()
    if has_more:
        print(f"mostrando {len(shown)}; hay más (sube --limit)", file=sys.stderr)
    lost = bootstrap.open_failure_trace().read()
    if not _missing_from_the_window(lost, shown, has_more):
        return 0
    how_many = "un número desconocido de" if lost.count is None else str(lost.count)
    print(
        f"INCOMPLETO: {how_many} eventos no se pudieron escribir "
        f"(último {lost.last_at or '?'}, {lost.last_error})",
        file=sys.stderr,
    )
    return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
