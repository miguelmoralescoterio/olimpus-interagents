"""Waiting on a child process with deadlines that are really enforced.

`proc.stdout.readline()` blocks until the child writes, so a clock checked
around it is never checked again. Here a thread does the blocking read and the
caller waits on a queue. Both waits fail loudly instead of returning nothing.
"""

from __future__ import annotations

import json
import queue
import threading
import time

from bin import shared

# Generous on purpose: a loaded machine is slow, not broken. Both stay well
# under pytest-timeout (pytest.ini), so the failure names what never happened.
LINE_TIMEOUT_S = 30.0
SESSION_TIMEOUT_S = 30.0


def _pump(stream, lines):
    for line in iter(stream.readline, ""):
        lines.put(line)
    lines.put(None)  # end of output


def _lines_of(proc):
    if not hasattr(proc, "_lines"):
        proc._lines = queue.Queue()
        threading.Thread(target=_pump, args=(proc.stdout, proc._lines), daemon=True).start()
    return proc._lines


def read_line(proc, timeout=LINE_TIMEOUT_S) -> str:
    """Next non-blank line of a text-mode child's stdout, stripped.

    Raises AssertionError if none arrives within `timeout` seconds or the child
    closes its stdout. Once used on a child, read its stdout only through this.
    """
    lines = _lines_of(proc)
    end = time.monotonic() + timeout
    while True:
        try:
            line = lines.get(timeout=max(0.0, end - time.monotonic()))
        except queue.Empty:
            raise AssertionError(f"no line from the child within {timeout}s") from None
        if line is None:
            lines.put(None)  # still closed for the next caller
            raise AssertionError(f"the child closed stdout (exit code {proc.poll()})")
        if line.strip():
            return line.strip()


def wait_for_session(ppid, timeout=SESSION_TIMEOUT_S) -> dict:
    """The state a listener writes once the bus has welcomed it.

    Raises AssertionError if it does not appear within `timeout` seconds.
    """
    path = shared.client_session_path(ppid)
    end = time.monotonic() + timeout
    while True:
        try:
            state = json.loads(path.read_text())
            if state.get("session_id"):
                return state
        except (json.JSONDecodeError, OSError):
            pass
        assert time.monotonic() < end, f"listener {ppid} did not connect within {timeout}s"
        time.sleep(0.05)
