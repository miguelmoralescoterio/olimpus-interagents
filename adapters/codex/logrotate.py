"""Size-based rotation of the file the service manager points stdout/stderr at.

launchd opens that file and hands it over as fds 1 and 2, so renaming it is not
enough: the same fds are pointed at a new file. The rename keeps the old inode
open until then, so a line written meanwhile lands in `<log>.1`, whole.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

# Sized for the normal log, not for the flood of OLIMPUSSW-1649 (197 MB in 3
# days), where 99% was one retry error with its own fix. Without that line the
# measured sample is about 1% of the volume, well under 1 MB a day: weeks per
# 5 MB file. A flood still stays under 20 MB, keeping a few hours of it.
MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3
CHECK_SECONDS = 60.0
# A failing rotation says so again every time the log grows by this share.
REPORT_EVERY_SHARE = 5


class LogRotator:
    def __init__(self, path: Path, max_bytes: int = MAX_BYTES, backups: int = BACKUPS,
                 fds: tuple[int, ...] = (1, 2)):
        self.path, self.max_bytes, self.backups, self.fds = path, max_bytes, backups, fds
        # Run by hand, stdout is a terminal or a pipe: not ours to move.
        self.owns_log = self._writes_to_path()
        self._reported_at: int | None = None

    def _writes_to_path(self) -> bool:
        try:
            return os.path.samestat(os.fstat(self.fds[0]), self.path.stat())
        except OSError:
            return False

    def check(self) -> bool:
        """Rotate if the log is over the limit. True when a new file was opened.

        Never raises: a failure is written to the log that could not be rotated.
        """
        if not self.owns_log:
            return False
        try:
            if self.path.exists():
                if self.path.stat().st_size <= self.max_bytes:
                    return False
                self._flush()
                self._shift()
            # A missing file is a rotation that renamed and could not reopen.
            self._reopen()
        except OSError as error:
            self._report(error)
            return False
        self._reported_at = None
        return True

    @staticmethod
    def _flush() -> None:
        sys.stdout.flush()
        sys.stderr.flush()

    def _shift(self) -> None:
        for index in range(self.backups, 1, -1):
            older = self._backup(index - 1)
            if older.exists():
                os.replace(older, self._backup(index))
        os.replace(self.path, self._backup(1))

    def _backup(self, index: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{index}")

    def _reopen(self) -> None:
        fresh = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            for fd in self.fds:
                os.dup2(fresh, fd)
        finally:
            if fresh not in self.fds:
                os.close(fresh)

    def _report(self, error: OSError) -> None:
        try:
            size = os.fstat(self.fds[-1]).st_size
            step = self.max_bytes // REPORT_EVERY_SHARE
            if self._reported_at is not None and size - self._reported_at < step:
                return
            line = (f"[codex-monitor] LOG ROTATION FAILED ({type(error).__name__}, "
                    f"errno {error.errno}): {self.path.name} keeps growing, {size} bytes\n")
            # Counted from after this line: the warning is not growth.
            self._reported_at = size + os.write(self.fds[-1], line.encode())
        except OSError:
            pass  # nowhere left to write; `--status` still shows the size


def status_lines(path: Path, max_bytes: int = MAX_BYTES) -> list[str]:
    """What `--status` says about the log, readable even if the log is not."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    lines = [f"log_bytes={size}"]
    if size > 2 * max_bytes:
        lines.append("log_rotation=OVERDUE")
    return lines
