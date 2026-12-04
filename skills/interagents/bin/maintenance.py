#!/usr/bin/env python3
"""Manual maintenance of the store. Nothing here runs on its own.

vacuum         give freed disk space back; the bus must be stopped.
purge-pending  delete never-received deliveries of a date range.
clean-clients  delete the files dead listeners left in clients/.

All only describe what they would do unless `--yes` is given.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_RUNTIME = Path.home() / ".olimpus/interagents/venv/bin/python"
if (__name__ == "__main__" and not os.environ.get("INTERAGENTS_NO_REEXEC")
        and _RUNTIME.exists() and Path(sys.prefix) != _RUNTIME.parent.parent):
    os.execv(str(_RUNTIME), [str(_RUNTIME), *sys.argv])  # pragma: no cover

from bin import bootstrap, clientsweep, compaction, eventschema, retention, shared
from bin.ports import MessageStore, SnapshotError

# Deliveries younger than this may still be waiting for their reader.
MIN_PENDING_AGE_DAYS = 1
STAMP = "%Y%m%dT%H%M%S%fZ"
# Between two delete batches, so a running bus can take the write lock.
BATCH_PAUSE_SECONDS = 0.05


def _server_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=2.0):
            return True
    except OSError:
        return False


def _stamp() -> str:
    return datetime.now(tz=timezone.utc).strftime(STAMP)


def _fail(reason: str) -> int:
    print(f"error: {reason}", file=sys.stderr)
    return 1


def _vacuum(store: MessageStore, args: argparse.Namespace) -> int:
    if _server_listening(args.host, args.port):
        return _fail("the bus is running; stop it (and its launchd job) first")
    free = shutil.disk_usage(shared.data_dir()).free
    if not args.yes:
        print(f"dry run: database={store.size_bytes()} bytes, free disk={free} bytes. "
              "Add --yes to VACUUM and replace all snapshots with a fresh one.")
        return 0
    try:
        report = compaction.compact(
            store, bootstrap.open_snapshots(), free_bytes=free,
            stamp_before=_stamp(), stamp_after=_stamp(),
        )
    except (compaction.CompactionError, SnapshotError) as e:
        return _fail(str(e))
    except Exception as e:
        return _fail(f"VACUUM failed: {type(e).__name__}")
    print(f"vacuum: {report.bytes_before} -> {report.bytes_after} bytes; "
          f"kept snapshot {report.snapshot}, removed {report.dropped}")
    if _server_listening(args.host, args.port):
        print("warning: a server started meanwhile; restart it so it reopens "
              "the database", file=sys.stderr)
    return 0


def _delete_pending(store: MessageStore, since: str, before: str) -> int:
    # Slices as small as the scheduler's: a bigger one locks the bus out for seconds.
    limit = min(store.retention_settings().batch_limit, retention.SLICE_ROWS)
    if limit < 1:
        raise ValueError("setting 'purge_batch_limit' must be at least 1")
    total = 0
    while True:
        # One transaction per batch, so a running bus can write in between.
        deleted = store.purge_pending_deliveries(since, before, limit)
        total += deleted
        if deleted < limit:
            return total
        time.sleep(BATCH_PAUSE_SECONDS)


def _purge_pending(store: MessageStore, args: argparse.Namespace) -> int:
    newest = datetime.now(tz=timezone.utc).date() - timedelta(days=MIN_PENDING_AGE_DAYS)
    if not args.since < args.before <= newest:
        return _fail(f"need --since < --before <= {newest.isoformat()}")
    since, before = args.since.isoformat(), args.before.isoformat()
    if not args.yes:
        count = store.count_pending_deliveries(since, before)
        print(f"dry run: {count} never-received deliveries of messages in "
              f"[{since}, {before}). Add --yes to delete them.")
        return 0
    events = bootstrap.open_event_recorder(store)
    try:
        total = _delete_pending(store, since, before)
    except Exception as e:
        # Batches already committed are in their own `purge_deleted` rows.
        events.record("manual_purge", code=eventschema.PURGE_FAILED, cutoff=before)
        return _fail(f"purge-pending stopped: {type(e).__name__}")
    events.record(
        "manual_purge", code=eventschema.PURGE_OK, count=total, cutoff=before,
        detail=f"message_deliveries={total}")
    print(f"purge-pending: deleted={total} in [{since}, {before})")
    return 0


def _clean_clients(store: MessageStore, args: argparse.Namespace) -> int:
    if not args.yes:
        report = clientsweep.sweep(delete=False)
        print(f"dry run: would delete {report.total}: {report.detail()}. "
              "Add --yes to delete them.")
        return 0
    try:
        report = clientsweep.sweep_and_record(store)
    except Exception as e:
        return _fail(f"clean-clients stopped: {type(e).__name__}")
    print(f"clean-clients: deleted={report.total}: {report.detail()}")
    return 1 if report.failed else 0


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="maintenance", description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    vacuum = commands.add_parser("vacuum", allow_abbrev=False)
    vacuum.add_argument("--host", default="127.0.0.1")
    vacuum.add_argument(
        "--port", type=int,
        default=int(os.environ.get("INTERAGENTS_PORT") or shared.DEFAULT_PORT),
    )
    vacuum.set_defaults(run=_vacuum)
    pending = commands.add_parser("purge-pending", allow_abbrev=False)
    pending.add_argument("--since", type=date.fromisoformat, required=True)
    pending.add_argument("--before", type=date.fromisoformat, required=True)
    pending.set_defaults(run=_purge_pending)
    clients = commands.add_parser("clean-clients", allow_abbrev=False)
    clients.set_defaults(run=_clean_clients)
    for command in (vacuum, pending, clients):
        command.add_argument("--yes", action="store_true", help="actually do it")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    store = bootstrap.open_existing_store()
    if store is None:
        return _fail("no database to maintain")
    try:
        return args.run(store, args)
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
