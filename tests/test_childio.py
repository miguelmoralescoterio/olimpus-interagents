"""A test that waits on a child process must give up, and say what for."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from bin import shared
from tests.childio import read_line, wait_for_session
from tests.waiting import WaitTimedOut

SHORT_S = 0.5
# Far above SHORT_S even on a loaded machine, far below the child's silence.
GAVE_UP_S = 10.0


@pytest.fixture
def child():
    procs = []

    def start(script):
        procs.append(subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, text=True))
        return procs[-1]

    yield start
    for proc in procs:
        proc.kill()
        proc.wait(timeout=10)
        proc.stdout.close()


@pytest.mark.parametrize("first_output", ["", "sys.stdout.write('half a line'); "])
def test_a_child_that_never_finishes_a_line_makes_the_read_give_up(child, first_output):
    # It writes in the end: a read that merely blocks would return instead of raising.
    proc = child(f"import sys, time; {first_output}sys.stdout.flush(); "
                 "time.sleep(20); print('late')")
    started = time.monotonic()

    with pytest.raises(WaitTimedOut, match=f"within {SHORT_S}s"):
        read_line(proc, timeout=SHORT_S)

    assert time.monotonic() - started < GAVE_UP_S


def test_lines_are_handed_out_one_at_a_time_without_the_blank_ones(child):
    proc = child("print(); print(' first '); print('second', flush=True); import time; time.sleep(30)")

    assert [read_line(proc), read_line(proc)] == ["first", "second"]


def test_a_child_that_ends_is_reported_at_once_and_on_every_read(child):
    proc = child("raise SystemExit(3)")
    proc.wait(timeout=30)

    for _attempt in ("first", "again"):
        with pytest.raises(AssertionError, match=r"closed stdout \(exit code 3\)"):
            read_line(proc, timeout=GAVE_UP_S)


def test_a_listener_that_never_connects_fails_the_wait(tmp_data_dir):
    with pytest.raises(WaitTimedOut, match=f"424242 did not connect within {SHORT_S}s"):
        wait_for_session(424242, timeout=SHORT_S)


@pytest.mark.parametrize("not_ready", ["", "{", '{"session_id": ""}'])
def test_a_half_written_state_is_not_a_connection(tmp_data_dir, not_ready):
    path = shared.client_session_path(424243)
    path.parent.mkdir(parents=True)
    path.write_text(not_ready)

    with pytest.raises(WaitTimedOut, match="did not connect"):
        wait_for_session(424243, timeout=SHORT_S)

    path.write_text('{"session_id": "s1"}')
    assert wait_for_session(424243, timeout=SHORT_S) == {"session_id": "s1"}
