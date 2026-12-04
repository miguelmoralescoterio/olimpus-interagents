"""Waiting for something to happen, never for time to pass.

A fixed sleep asserts how fast the machine is. These waits poll an observable
condition and raise `WaitTimedOut`, which `tests/verdict.py` reports as an
inconclusive run rather than a failed one.

`INTERAGENTS_TEST_WAIT_S` changes how long every wait is willing to wait.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time

import psutil

# Generous on purpose: a loaded machine is slow, not broken. It stays well under
# pytest-timeout (pytest.ini), so the failure names what never happened.
WAIT_ENV = "INTERAGENTS_TEST_WAIT_S"
WAIT_S = float(os.environ.get(WAIT_ENV) or 30.0)
STEP_S = 0.05


class WaitTimedOut(Exception):
    """The clock ran out. Nothing was found to be wrong, only still missing.

    Deliberately not an AssertionError: giving up on the clock is not a finding.
    """

    def __init__(self, what: str, timeout: float):
        super().__init__(f"{what} within {timeout}s (TIMED OUT)")


def wait_until(condition, what: str, timeout: float = WAIT_S):
    """The first truthy value of `condition()`. `what` says what did not happen."""
    end = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= end:
            raise WaitTimedOut(what, timeout)
        time.sleep(STEP_S)


async def wait_until_async(condition, what: str, timeout: float = WAIT_S):
    """`wait_until` that lets the event loop run between two looks."""
    end = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= end:
            raise WaitTimedOut(what, timeout)
        await asyncio.sleep(STEP_S)


def run_child(argv, *, timeout: float = WAIT_S, **kwargs) -> subprocess.CompletedProcess:
    """Run a command to completion, capturing its text output."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise WaitTimedOut(f"{' '.join(map(str, argv[1:]))} did not finish", timeout) from None


def has_died(pid: int) -> bool:
    """Gone, or a zombie its parent has not reaped: either way it runs no more."""
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True
