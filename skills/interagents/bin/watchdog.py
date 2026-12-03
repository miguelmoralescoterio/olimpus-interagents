"""One watchdog pass, meant to be run on an interval by launchd.

It runs outside the server, so it can see it die and its work never blocks the
bus. Events go to `watchdog.log` and stdout; the last observation to
`watchdog.state.json`. Exit 1 when the server is down, a snapshot failed or the
last verified one is too old.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_RUNTIME = Path.home() / ".olimpus/interagents/venv/bin/python"
if (__name__ == "__main__" and not os.environ.get("INTERAGENTS_NO_REEXEC")
        and _RUNTIME.exists() and Path(sys.prefix) != _RUNTIME.parent.parent):
    os.execv(str(_RUNTIME), [str(_RUNTIME), *sys.argv])  # pragma: no cover

import websockets

from bin import bootstrap, shared, vigil

PROBE_TIMEOUT_S = 5.0
VERIFY_EVERY_S = 1800.0
STALE_AFTER_S = 3 * VERIFY_EVERY_S
# The launchd job's StartInterval.
PASS_INTERVAL_S = 120.0
# Passes further apart than this were not watching: asleep, stopped or unloaded.
GAP_AFTER_S = 3 * PASS_INTERVAL_S
# Events that also belong in the rescue registry.
RESCUE_KINDS = ("server_down", "server_up", "server_restarted")
KEEP = 3
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 2


def log_path() -> Path:
    return shared.data_dir() / "watchdog.log"


def state_path() -> Path:
    return shared.watchdog_state_path()


async def _handshake(host: str, port: int) -> None:
    # The upgrade needs the server's event loop to answer; an open port alone
    # does not prove that. No token is sent.
    async with websockets.connect(
        f"ws://{host}:{port}/", open_timeout=PROBE_TIMEOUT_S, close_timeout=1.0,
    ):
        pass


def _server_pid(host: str, port: int) -> int | None:
    try:
        return int(shared.pidfile_path(port, host).read_text().strip())
    except (OSError, ValueError):
        return None


def probe(host: str, port: int) -> vigil.Probe:
    try:
        asyncio.run(_handshake(host, port))
    except (OSError, asyncio.TimeoutError, websockets.WebSocketException):
        return vigil.Probe(up=False)
    return vigil.Probe(up=True, pid=_server_pid(host, port))


def _read_state() -> dict:
    try:
        state = json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_state(state: dict) -> None:
    partial = state_path().with_suffix(".partial")
    partial.write_text(json.dumps(state))
    os.replace(partial, state_path())


def _record(events: list[dict], at: str) -> None:
    if not events:
        return
    shared.rotate_log_if_needed(log_path(), LOG_MAX_BYTES, LOG_BACKUPS)
    lines = [json.dumps({"at": at, **event}) for event in events]
    with open(log_path(), "a", encoding="utf-8") as stream:
        stream.writelines(f"{line}\n" for line in lines)
    for line in lines:
        print(line, flush=True)


def _note_rescues(previous: dict, events: list[dict], now: float) -> None:
    registry = bootstrap.open_rescue_recorder()
    last = previous.get("checked_at")
    if last is not None and now - last > GAP_AFTER_S:
        registry.note("watch_gap", count=round(now - last))
    for event in events:
        if event["event"] in RESCUE_KINDS:
            registry.note(event["event"])


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=shared.DEFAULT_PORT)
    parser.add_argument("--verify-every-seconds", type=float, default=VERIFY_EVERY_S,
                        help="integrity-check the newest snapshot this often (0: every pass)")
    parser.add_argument("--stale-after-seconds", type=float, default=STALE_AFTER_S,
                        help="report when the last verified snapshot is older than this")
    parser.add_argument("--keep", type=int, default=KEEP,
                        help="snapshots kept besides the newest verified one")
    args = parser.parse_args(argv)
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    shared.secure_dir(shared.data_dir())
    now = datetime.now(tz=timezone.utc)
    previous = _read_state()
    window = vigil.restore_window_s(args.verify_every_seconds, PASS_INTERVAL_S)
    state, events = vigil.run_once(
        previous=previous,
        probe=probe(args.host, args.port),
        snapshots=bootstrap.open_snapshots(),
        now=now.timestamp(),
        stamp=now.strftime("%Y%m%dT%H%M%S%fZ"),
        policy=vigil.Policy(
            args.verify_every_seconds, args.stale_after_seconds, args.keep,
        ),
    )
    state["restore_window_s"] = window
    for event in events:
        if event["event"] in ("backup_verified", "verified_backup_stale"):
            event["restore_window_s"] = window
    _record(events, now.isoformat())
    _note_rescues(previous, events, now.timestamp())
    _write_state(state)
    failed = (not state["up"] or state["stale"]
              or any(e["event"] in vigil.FAILURES for e in events))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
