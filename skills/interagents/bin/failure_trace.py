"""Events that could not be written, counted outside the database.

If the database is what fails, noting the loss in it would not note it. Only
the exception's type is kept: its message can quote the row.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from bin import shared
from bin.ports import LostEvents

log = logging.getLogger("interagents.events")


class FileFailureTrace:
    def __init__(self, path: Path) -> None:
        self.path = path

    def note(self, *, error: str, at: str) -> None:
        previous = self.read()
        if previous is None:
            count = 1
        else:
            # An unreadable trace stays unknown: restarting at 1 would understate it.
            count = None if previous.count is None else previous.count + 1
        try:
            shared.secure_dir(self.path.parent)
            partial = self.path.with_name(self.path.name + ".partial")
            partial.write_text(json.dumps({"count": count, "last_at": at, "last_error": error}))
            shared.secure_file(partial)
            os.replace(partial, self.path)
        except OSError as e:
            log.warning("lost event could not be counted: %s", type(e).__name__)

    def read(self) -> LostEvents | None:
        """None when nothing was ever lost. A trace that cannot be read is
        reported with an unknown count, never as nothing lost."""
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            return LostEvents(count=None, last_at="", last_error=type(e).__name__)
        try:
            data = json.loads(raw)
            count = data["count"]
            return LostEvents(
                count=None if count is None else int(count), last_at=str(data["last_at"]),
                last_error=str(data["last_error"]),
            )
        except (ValueError, KeyError, TypeError) as e:
            return LostEvents(count=None, last_at="", last_error=type(e).__name__)
