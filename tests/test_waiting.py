"""The test waits: they follow the condition and say when the clock beat them."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import psutil
import pytest

from tests.waiting import WaitTimedOut, has_died, run_child, wait_until, wait_until_async

SHORT_S = 0.2


def _answers(*values):
    pending = iter(values)
    return lambda: next(pending)


def _wait_in_a_loop(condition, what, timeout):
    return asyncio.new_event_loop().run_until_complete(
        wait_until_async(condition, what, timeout))


WAITS = pytest.mark.parametrize("wait", [wait_until, _wait_in_a_loop], ids=["sync", "async"])


@WAITS
def test_the_wait_ends_with_the_first_thing_the_condition_finds(wait):
    assert wait(_answers(None, "", "found", "later"), "never shown", 30.0) == "found"


@WAITS
def test_a_condition_that_never_holds_is_reported_as_a_timeout(wait):
    with pytest.raises(WaitTimedOut, match=rf"nobody came within {SHORT_S}s \(TIMED OUT\)"):
        wait(lambda: False, "nobody came", SHORT_S)


@WAITS
def test_a_condition_that_already_holds_needs_no_time_at_all(wait):
    assert wait(lambda: "there", "never shown", 0.0) == "there"


def test_a_command_that_outlives_its_deadline_is_a_timeout_not_a_result():
    with pytest.raises(WaitTimedOut, match=rf"did not finish within {SHORT_S}s \(TIMED OUT\)"):
        run_child([sys.executable, "-c", "import time; time.sleep(30)"], timeout=SHORT_S)


def test_a_finished_command_hands_back_its_exit_code_and_output():
    done = run_child([sys.executable, "-c", "print('out'); raise SystemExit(3)"])

    assert (done.returncode, done.stdout) == (3, "out\n")


def test_a_killed_child_counts_as_dead_before_and_after_it_is_reaped():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    alive_before = has_died(child.pid)
    child.kill()
    # Nobody has reaped it yet, so what is left is the zombie.
    process = psutil.Process(child.pid)
    wait_until(lambda: process.status() == psutil.STATUS_ZOMBIE, "the child did not die")
    as_zombie = has_died(child.pid)
    child.wait()

    assert (alive_before, as_zombie, has_died(child.pid)) == (False, True, True)
