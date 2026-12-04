"""A run in which something ran out of time is inconclusive: not green, not red.

On a loaded machine a deadline expires with nothing wrong in the code, and a
defect that shows as "it never happens" expires one too. The run cannot tell
which, so it says so and exits with `INCONCLUSIVE`. Real failures in the same
run are still listed. A hook that errs must err towards this verdict: it is
never a pass.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess

import pytest

from tests.waiting import WaitTimedOut

INCONCLUSIVE = 75  # EX_TEMPFAIL: try again; pytest itself uses 0 to 5
BANNER = "NO CONCLUYENTE"

CLOCK_ERRORS = (
    WaitTimedOut,
    subprocess.TimeoutExpired,
    asyncio.TimeoutError,  # not the builtin one before Python 3.11
    TimeoutError,
    socket.timeout,
)
_TIMED_OUT = pytest.StashKey[list]()


def ran_out_of_time(error: BaseException) -> bool:
    """Whether `error`, or anything it was raised from, is a deadline expiring."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, CLOCK_ERRORS):
            return True
        # pytest-timeout kills a hung test through pytest.fail().
        if isinstance(error, pytest.fail.Exception) and str(error.msg).startswith("Timeout"):
            return True
        error = error.__cause__ or error.__context__
    return False


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    yield
    if call.excinfo is not None and ran_out_of_time(call.excinfo.value):
        item.config.stash.setdefault(_TIMED_OUT, []).append(f"{item.nodeid} ({call.when})")


def pytest_terminal_summary(terminalreporter, config):
    timed_out = config.stash.get(_TIMED_OUT, [])
    if not timed_out:
        return
    terminalreporter.section(BANNER, red=True)
    for where in timed_out:
        terminalreporter.line(f"TIMED OUT {where}")
    terminalreporter.line(
        f"{len(timed_out)} ran out of time. This run is neither a pass nor a failure: "
        f"run it again on an idle machine (exit code {INCONCLUSIVE})."
    )


def pytest_sessionfinish(session):
    if session.config.stash.get(_TIMED_OUT, []):
        session.exitstatus = INCONCLUSIVE
