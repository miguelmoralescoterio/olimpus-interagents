"""A run that gave up on the clock must read as inconclusive, never as a verdict."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from tests.verdict import BANNER, INCONCLUSIVE
from tests.waiting import WAIT_ENV, run_child

REPO = Path(__file__).resolve().parent.parent
HOOKS = (
    "from tests.verdict import pytest_runtest_makereport, pytest_sessionfinish, "
    "pytest_terminal_summary\n"
)
PASSED, FAILED = 0, 1


def _run_suite(tmp_path, body, **env):
    """A real pytest run, with these hooks, over one throwaway test file."""
    (tmp_path / "conftest.py").write_text(HOOKS)
    (tmp_path / "pytest.ini").write_text("[pytest]\ntimeout_method = signal\n")
    (tmp_path / "test_sample.py").write_text(body)
    return run_child(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-c", str(tmp_path / "pytest.ini"), str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(REPO), **env}, cwd=tmp_path, timeout=90.0,
    )


@pytest.mark.slow
@pytest.mark.parametrize("body", [
    "from tests.waiting import wait_until\n"
    "def test_x():\n    wait_until(lambda: False, 'it did not', 0.1)\n",
    "import subprocess\n"
    "def test_x():\n    raise subprocess.TimeoutExpired('cmd', 1)\n",
    "import asyncio\n"
    "def test_x():\n"
    "    async def slow():\n        await asyncio.wait_for(asyncio.sleep(30), 0.1)\n"
    "    asyncio.new_event_loop().run_until_complete(slow())\n",
    "import time, pytest\n"
    "@pytest.mark.timeout(0.2)\ndef test_x():\n    time.sleep(30)\n",
    "def test_x():\n"
    "    try:\n        raise TimeoutError\n"
    "    except TimeoutError:\n        assert False, 'wrapped'\n",
    "import pytest\nfrom tests.waiting import wait_until\n"
    "@pytest.fixture\ndef bus():\n    wait_until(lambda: False, 'no bus', 0.1)\n"
    "def test_x(bus):\n    pass\n",
], ids=["wait", "child", "asyncio", "pytest-timeout", "wrapped", "in-setup"])
def test_a_run_that_gave_up_on_the_clock_is_inconclusive(tmp_path, body):
    done = _run_suite(tmp_path, body)

    assert done.returncode == INCONCLUSIVE, done.stdout
    assert BANNER in done.stdout and "TIMED OUT test_sample.py::test_x" in done.stdout


@pytest.mark.slow
@pytest.mark.parametrize("body, exit_code", [
    ("def test_x():\n    assert 1 == 2\n", FAILED),
    ("import pytest\ndef test_x():\n    pytest.fail('Wrong total')\n", FAILED),
    ("def test_x():\n    assert 1 == 1\n", PASSED),
], ids=["defect", "pytest-fail", "green"])
def test_a_run_that_reached_its_verdicts_keeps_them(tmp_path, body, exit_code):
    done = _run_suite(tmp_path, body)

    assert done.returncode == exit_code, done.stdout
    assert BANNER not in done.stdout


@pytest.mark.slow
def test_a_real_failure_next_to_a_timeout_is_still_listed(tmp_path):
    done = _run_suite(tmp_path, (
        "from tests.waiting import wait_until\n"
        "def test_x():\n    wait_until(lambda: False, 'it did not', 0.1)\n"
        "def test_y():\n    assert 1 == 2\n"
    ))

    assert done.returncode == INCONCLUSIVE, done.stdout
    assert "FAILED test_sample.py::test_y" in done.stdout
    assert "1 ran out of time" in done.stdout


@pytest.mark.slow
def test_the_length_of_every_wait_comes_from_the_environment(tmp_path):
    done = _run_suite(
        tmp_path,
        "from tests.waiting import wait_until\n"
        "def test_x():\n    wait_until(lambda: False, 'it did not')\n",
        **{WAIT_ENV: "0.25"},
    )

    assert "it did not within 0.25s (TIMED OUT)" in done.stdout, done.stdout
    assert done.returncode == INCONCLUSIVE
