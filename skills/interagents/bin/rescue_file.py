"""Rescue registry adapter: an append-only JSON-lines file.

It lives outside the database on purpose: restoring a snapshot must not erase the
record of having had to restore it.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path

from bin import shared
from bin.ports import RescueEntry, RescueLogMissing, RescueLogUnreadable, RescueRecords


def _line(entry: RescueEntry) -> bytes:
    return (json.dumps(asdict(entry)) + "\n").encode()


def _parse(raw: bytes) -> RescueEntry | None:
    try:
        data = json.loads(raw)
        return RescueEntry(
            at=str(data["at"]), kind=str(data["kind"]), code=str(data["code"]),
            agent=str(data["agent"]), count=int(data["count"]),
        )
    except (ValueError, KeyError, TypeError):
        return None


class FileRescueLog:
    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, entry: RescueEntry) -> None:
        shared.secure_dir(self.path.parent)
        self._open_registry(entry.at)
        fd = os.open(self.path, os.O_RDWR | os.O_APPEND)
        try:
            os.write(fd, self._separator(fd) + _line(entry))
        finally:
            os.close(fd)

    def _open_registry(self, at: str) -> None:
        """A new registry says since when it covers anything."""
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        try:
            os.write(fd, _line(RescueEntry(at=at, kind="opened")))
        finally:
            os.close(fd)

    @staticmethod
    def _separator(fd: int) -> bytes:
        # A line cut short by a crash must not swallow the next one.
        size = os.fstat(fd).st_size
        return b"" if not size or os.pread(fd, 1, size - 1) == b"\n" else b"\n"

    def read(self) -> RescueRecords:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            raise RescueLogMissing("no rescue registry yet") from None
        except OSError as e:
            raise RescueLogUnreadable(type(e).__name__) from e
        parsed = [_parse(line) for line in raw.splitlines() if line.strip()]
        entries = tuple(entry for entry in parsed if entry is not None)
        return RescueRecords(entries=entries, damaged=len(parsed) - len(entries))
