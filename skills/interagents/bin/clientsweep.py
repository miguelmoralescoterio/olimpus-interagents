"""Delete the files that dead listeners left in `clients/`.

A key (the pid the files are named after) is dead only when its process is gone
(no such pid, or the pid now belongs to a process started at another time than
the one that joined), its listener process is gone and nobody holds its lock.
Anything that cannot be proved stays, and is counted. A `.cursor` has no pid: it
goes only when no surviving `.session` or `.identity` names its session.
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from bin import eventschema, identity, shared
from bin.ports import EventRecord, MessageStore

log = logging.getLogger("interagents.clientsweep")

# Extra margin, never the proof: a cursor this new may belong to a listener
# whose state file was written while this sweep was reading.
CURSOR_MIN_AGE_S = 3600.0
_KEYED = (".session", ".identity", ".lock")  # the lock goes last


@dataclass
class Report:
    removed: Counter = field(default_factory=Counter)  # would remove, in a dry run
    kept: Counter = field(default_factory=Counter)
    unverifiable: int = 0  # keys or cursors nothing could be proved about
    unreadable: int = 0  # kept state files whose session cannot be known
    reused: int = 0  # keys whose pid now belongs to another process
    failed: int = 0
    names: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.removed.values())

    def detail(self) -> str:
        counts = {suffix[1:]: n for suffix, n in self.removed.items()}
        counts.update(
            kept=sum(self.kept.values()), unverifiable=self.unverifiable + self.unreadable,
            reused=self.reused, failed=self.failed)
        return eventschema.table_counts(eventschema.CLIENT_COUNTS, counts)


def _process(pid: int) -> str:
    """`dead` only on proof. `kill(0)` would signal a group, so no pid <= 0."""
    if pid <= 0:
        return "unknown"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "alive"
    except (OSError, OverflowError):
        return "unknown"
    return "alive"


def _read(path: Path) -> dict | None:
    """None when it is there and cannot be understood."""
    try:
        data = json.loads(path.read_text())
        str(data["session_id"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return data


def _lock(path: Path) -> tuple[str, int | None]:
    """(`free`, fd held) / (`held`, None) / (`absent`, None) / (`unknown`, None)."""
    try:
        fd = os.open(path, os.O_WRONLY)
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "unknown", None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        return ("held" if e.errno in (errno.EAGAIN, errno.EACCES) else "unknown"), None
    return "free", fd


def _listener(session: Path) -> str:
    data = _read(session)
    try:
        return _process(int(data["listener_pid"]))
    except (TypeError, KeyError, ValueError):
        return "unknown"


def _verdict(key: str, files: dict[str, Path], reused: bool) -> tuple[str, int | None]:
    """The state of one key, and its lock held when the state is `dead`. A live
    pid that is not the process that joined proves that one is gone."""
    state = "dead" if reused else _process(int(key))
    if state != "dead":
        return state, None
    if ".session" in files:
        state = _listener(files[".session"])
        if state != "dead":
            return state, None
    lock, fd = _lock(files.get(".lock") or files[next(iter(files))].with_name(f"{key}.lock"))
    if lock in ("held", "unknown"):
        return ("alive" if lock == "held" else "unknown"), None
    return "dead", fd


def _remove(path: Path, report: Report, delete: bool) -> bool:
    if delete:
        try:
            path.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            report.failed += 1
            return False
        report.names.append(path.name)
    report.removed[path.suffix] += 1
    return True


def _keep(paths, report: Report) -> set[str]:
    """Count them as kept and return the sessions they name. An unreadable one
    is reported: while there is one, no cursor can be called an orphan."""
    sessions = set()
    for path in paths:
        report.kept[path.suffix] += 1
        if path.suffix == ".lock":
            continue
        data = _read(path)
        if data is not None:
            sessions.add(str(data["session_id"]))
        elif path.exists():
            report.unreadable += 1
    return sessions


def _reused(key: str, files: dict[str, Path]) -> bool:
    if ".identity" not in files:
        return False
    try:
        return identity.read(int(key)) is None and files[".identity"].exists()
    except identity.IdentityUnreadable:
        return False


def _sweep_key(key: str, files: dict[str, Path], report: Report, delete: bool) -> set[str]:
    reused = _process(int(key)) == "alive" and _reused(key, files)
    report.reused += reused
    state, fd = _verdict(key, files, reused)
    try:
        if state != "dead":
            report.unverifiable += state == "unknown"
            return _keep(files.values(), report)
        stuck = [files[s] for s in _KEYED if s in files and not _remove(files[s], report, delete)]
        return _keep(stuck, report)
    finally:
        if fd is not None:
            os.close(fd)


def sweep(*, delete: bool, now: float | None = None) -> Report:
    directory = shared.clients_dir()
    report = Report()
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return report
    # Cursors are listed before any state file is read: one born in between is
    # not in this list, so it cannot be taken for an orphan.
    cursors = [p for p in entries if p.suffix == ".cursor"]
    keys: dict[str, dict[str, Path]] = {}
    for path in directory.iterdir():
        if path.suffix in _KEYED and path.stem.isdigit():
            keys.setdefault(path.stem, {})[path.suffix] = path
    referenced: set[str] = set()
    for key, files in keys.items():
        referenced |= _sweep_key(key, files, report, delete)
    _sweep_cursors(cursors, referenced, time.time() if now is None else now, report, delete)
    return report


def _sweep_cursors(cursors, referenced, now, report: Report, delete: bool) -> None:
    blind = report.unreadable > 0
    for path in cursors:
        try:
            age = now - path.stat().st_mtime
        except FileNotFoundError:
            continue
        except OSError:
            report.unverifiable += 1
            age = 0.0
        if blind or path.stem in referenced or age <= CURSOR_MIN_AGE_S:
            report.kept[path.suffix] += 1
        else:
            _remove(path, report, delete)


def sweep_and_record(store: MessageStore) -> Report:
    """Delete, leaving the trail. The `started` row is written first and its
    failure propagates: what cannot be accounted for is not deleted."""
    def row(code: str, report: Report) -> None:
        store.record_event(EventRecord(
            kind="clients_sweep", at=datetime.now(tz=timezone.utc).isoformat(),
            code=code, count=report.total, detail=report.detail()))

    row(eventschema.SWEEP_STARTED, Report())
    try:
        report = sweep(delete=True)
    except Exception:
        row(eventschema.PURGE_FAILED, Report())
        raise
    for name in report.names:
        log.info("clients sweep removed %s", name)
    row(eventschema.PURGE_FAILED if report.failed else eventschema.PURGE_OK, report)
    return report
