"""What fell, whether it came back, and what had to be done by hand.

report   the registry of the last days.
note     record a manual action the bus cannot see by itself.

Exit 0: read whole. Exit 1: could not be read, which says nothing about whether
there were rescues. Exit 3: read, but something may be missing.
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
import json
from datetime import datetime, timedelta, timezone

from bin import bootstrap, rescuelog, shared
from bin.ports import RescueLogUnreadable

EXIT_UNREADABLE = 1
EXIT_INCOMPLETE = 3
# Printed right under the counts: a zero must not travel without its limits.
LIMITS = (
    "These count only what left a trace: a manual action nobody noted does not appear.",
    "A hung agent leaves no row here: a quiet report does not mean every agent is alive.",
)
# Three missed watchdog passes (it runs every 120 s).
WATCHDOG_STALE_AFTER_S = 360.0


def _last_pass_at() -> float | None:
    try:
        return float(json.loads(shared.watchdog_state_path().read_text())["checked_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _line(entries, index: int) -> str:
    entry = entries[index]
    detail = f" {entry.code}" if entry.code else ""
    detail += f" {entry.agent}" if entry.agent else ""
    detail += f" {entry.count}s" if entry.count else ""
    if entry.kind == "server_down":
        detail += f" -> {rescuelog.outcome(entries, index)}"
    return f"{entry.at:<33} {entry.kind}{detail}"


def _report(args: argparse.Namespace) -> int:
    now = datetime.now(tz=timezone.utc)
    since = (now - timedelta(days=args.days)).isoformat()
    try:
        records = bootstrap.open_rescue_log().read()
    except RescueLogUnreadable as e:
        print(f"UNREADABLE: {e}. This does not mean there were no rescues.", file=sys.stderr)
        return EXIT_UNREADABLE
    summary = rescuelog.summarize(records, since)
    print(f"last {args.days} days: manual rescues noted={summary.manual} "
          f"outages={summary.outages} crashes={summary.crashes} "
          f"restarts={summary.restarts}")
    print("\n".join(LIMITS))
    for index in range(len(summary.entries)):
        print(_line(summary.entries, index))
    sys.stdout.flush()
    reasons = rescuelog.blind_spots(
        records, since, lost=bootstrap.open_rescue_failure_trace().read(),
        last_pass_at=_last_pass_at(), now=now.timestamp(),
        stale_after_s=WATCHDOG_STALE_AFTER_S,
    )
    for reason in reasons:
        print(f"INCOMPLETE: {reason}", file=sys.stderr)
    return EXIT_INCOMPLETE if reasons else 0


def _note(args: argparse.Namespace) -> int:
    recorder = bootstrap.open_rescue_recorder()
    if not recorder.note("manual", code=args.what, agent=args.agent or ""):
        print("error: the rescue was NOT recorded", file=sys.stderr)
        return 1
    print(f"noted: manual {args.what}")
    return 0


def _days(raw: str) -> int:
    value = int(raw)
    if not 1 <= value <= 3650:
        raise argparse.ArgumentTypeError("must be between 1 and 3650")
    return value


def _agent(raw: str) -> str:
    if not shared.validate_name(raw):
        raise argparse.ArgumentTypeError("not an agent name")
    return raw


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rescues", description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", allow_abbrev=False)
    report.add_argument("--days", type=_days, default=7)
    report.set_defaults(run=_report)
    note = commands.add_parser("note", allow_abbrev=False)
    note.add_argument("--what", required=True, choices=rescuelog.MANUAL_ACTIONS)
    note.add_argument("--agent", type=_agent)
    note.set_defaults(run=_note)
    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
