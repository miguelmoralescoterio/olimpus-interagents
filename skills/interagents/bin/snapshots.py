"""SQLite snapshot adapter: copy-on-write clones of the live database.

A full copy of a large database every few minutes costs gigabytes of writes. On
APFS `cp -c` only clones metadata, so the write lock that keeps the database
file and its WAL consistent is held for milliseconds. Elsewhere it degrades to a
plain copy made under that same lock.

Snapshots live on the same disk as the database: they cover corruption and
accidental deletion, not the loss of the machine.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

from bin import shared
from bin.ports import SnapshotError

SUFFIX = ".sqlite3"
# Recent commits live in the WAL until a checkpoint: without it a clone is an
# older database that still passes every check.
_LIVE_COMPANIONS = ("-wal", "-shm")
VERIFIED = ".ok"
_COMPANIONS = ("", "-wal", "-shm", VERIFIED)


def _clone_file(source: Path, target: Path) -> None:
    cloned = subprocess.run(["cp", "-c", str(source), str(target)], capture_output=True)
    if cloned.returncode != 0:
        shutil.copyfile(source, target)


def _healthy(path: Path) -> bool:
    """Check the snapshot and leave it as one self-contained file.

    Whether closing a WAL database folds the WAL in and removes it depends on the
    SQLite build, so a sound snapshot is switched out of WAL mode explicitly.
    """
    conn = sqlite3.connect(str(path))
    try:
        verdict = conn.execute("pragma quick_check").fetchone()[0]
        # An empty file also passes quick_check, so the bus's own table has to be there.
        has_messages = conn.execute(
            "select 1 from sqlite_master where type = 'table' and name = 'messages'",
        ).fetchone() is not None
        return (verdict == "ok" and has_messages
                and conn.execute("pragma journal_mode = delete").fetchone()[0] == "delete")
    finally:
        conn.close()


class SqliteSnapshots:
    def __init__(self, source: Path, directory: Path) -> None:
        self.source = Path(source)
        self.directory = Path(directory)

    def take(self, stamp: str) -> str:
        """Snapshot the database as `<stamp>.sqlite3`; raise if none was written."""
        if not self.source.is_file():
            raise SnapshotError("no database to snapshot")
        shared.secure_dir(self.directory)
        # A pass killed midway never cleaned up after itself.
        for leftover in self.directory.glob("*.partial*"):
            leftover.unlink(missing_ok=True)
        name = f"{stamp}{SUFFIX}"
        partial = self.directory / f"{name}.partial"
        try:
            self._copy_consistently(partial)
            self._publish(partial, self.directory / name)
        except (OSError, sqlite3.Error) as e:
            self._discard_partial(partial)
            raise SnapshotError(f"{type(e).__name__}: {e}") from e
        return name

    def _copy_consistently(self, partial: Path) -> None:
        # The write lock stops commits and WAL resets while the files are read.
        conn = sqlite3.connect(str(self.source), isolation_level=None)
        try:
            conn.execute("begin immediate")
            _clone_file(self.source, partial)
            for suffix in _LIVE_COMPANIONS:
                companion = Path(f"{self.source}{suffix}")
                if companion.is_file():
                    _clone_file(companion, Path(f"{partial}{suffix}"))
            conn.execute("rollback")
        finally:
            conn.close()

    def _publish(self, partial: Path, final: Path) -> None:
        if not partial.is_file() or partial.stat().st_size == 0:
            raise SnapshotError("the snapshot file was not written")
        for suffix in _LIVE_COMPANIONS:
            companion = Path(f"{partial}{suffix}")
            if companion.is_file():
                os.replace(companion, f"{final}{suffix}")
        # The database last: a published name implies its companions are there.
        os.replace(partial, final)
        shared.secure_file(final)

    def _discard_partial(self, partial: Path) -> None:
        for suffix in ("", *_LIVE_COMPANIONS):
            Path(f"{partial}{suffix}").unlink(missing_ok=True)

    def names(self) -> list[str]:
        """Published snapshots, oldest first (stamps sort chronologically)."""
        return sorted(p.name for p in self.directory.glob(f"*{SUFFIX}"))

    def is_verified(self, name: str) -> bool:
        return (self.directory / f"{name}{VERIFIED}").is_file()

    def verify(self, name: str) -> bool:
        """Integrity check of the snapshot (never of the live database, which it
        would lock for seconds); only one that passes is marked as good."""
        path = self.directory / name
        if not path.is_file():
            return False
        try:
            healthy = _healthy(path)
        except sqlite3.DatabaseError:
            return False
        if healthy:
            (self.directory / f"{name}{VERIFIED}").touch(mode=0o600)
        return healthy

    def remove(self, name: str) -> None:
        for suffix in _COMPANIONS:
            (self.directory / f"{name}{suffix}").unlink(missing_ok=True)
