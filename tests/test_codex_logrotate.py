"""The Codex monitor's log stays bounded, loses no line and fails out loud."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.waiting import run_child

REPO = Path(__file__).resolve().parents[1]
ADAPTERS = REPO / "adapters/codex"
spec = importlib.util.spec_from_file_location("codex_logrotate", ADAPTERS / "logrotate.py")
logrotate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(logrotate)

LIMIT = 100
BIG = "x" * LIMIT + "\n"


@pytest.fixture
def log(tmp_path):
    """A log file and an fd writing to it, as launchd hands one over."""
    directory = tmp_path / "monitor"
    directory.mkdir()
    path = directory / "monitor.log"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    yield SimpleNamespace(path=path, fd=fd, write=lambda text: os.write(fd, text.encode()))
    os.close(fd)
    directory.chmod(0o700)


def _rotator(log, backups=2):
    return logrotate.LogRotator(log.path, max_bytes=LIMIT, backups=backups, fds=(log.fd,))


def _read(log, suffix=""):
    return log.path.with_name(log.path.name + suffix).read_text()


@pytest.mark.parametrize("size, rotated", [(LIMIT, False), (LIMIT + 1, True)])
def test_the_log_rotates_only_once_it_is_over_the_limit(log, size, rotated):
    rotator = _rotator(log)
    log.write("x" * size)

    assert rotator.check() is rotated
    assert log.path.with_name("monitor.log.1").exists() is rotated


def test_writing_goes_on_in_a_fresh_private_file(log):
    rotator = _rotator(log)
    log.write(BIG)
    rotator.check()
    log.write("after\n")

    assert (_read(log, ".1"), _read(log)) == (BIG, "after\n")
    assert log.path.stat().st_mode & 0o777 == 0o600


def test_a_log_truncated_by_hand_after_rotating_is_written_from_the_start(log):
    rotator = _rotator(log)
    log.write(BIG)
    rotator.check()
    log.write("before\n")
    os.truncate(log.path, 0)
    log.write("after\n")

    assert _read(log) == "after\n"


def test_only_the_declared_number_of_backups_is_kept(log):
    rotator = _rotator(log, backups=2)
    for turn in ("first", "second", "third"):
        log.write(turn + BIG)
        rotator.check()

    assert sorted(p.name for p in log.path.parent.iterdir()) == [
        "monitor.log", "monitor.log.1", "monitor.log.2"]
    assert (_read(log, ".1"), _read(log, ".2")) == ("third" + BIG, "second" + BIG)


def test_output_that_is_not_the_log_is_left_alone(log, tmp_path):
    log.write(BIG)
    elsewhere = os.open(tmp_path / "terminal", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        rotator = logrotate.LogRotator(log.path, max_bytes=LIMIT, fds=(elsewhere,))
        outcome = rotator.check()
    finally:
        os.close(elsewhere)

    assert (outcome, _read(log)) == (False, BIG)


def test_a_missing_log_means_nothing_to_rotate(tmp_path):
    assert logrotate.LogRotator(tmp_path / "none.log", fds=(1,)).check() is False


def test_a_rotation_that_cannot_happen_says_so_in_the_log(log):
    rotator = _rotator(log)
    log.write(BIG)
    log.path.parent.chmod(0o500)

    assert rotator.check() is False
    log.write("still writing\n")

    assert "LOG ROTATION FAILED (PermissionError, errno 13)" in _read(log)
    assert _read(log).endswith("still writing\n")


def test_a_failing_rotation_does_not_flood_the_log_but_keeps_saying_it(log):
    rotator = _rotator(log)
    log.write(BIG)
    log.path.parent.chmod(0o500)
    rotator.check()
    rotator.check()
    once = _read(log).count("LOG ROTATION FAILED")
    log.write("y" * LIMIT)
    rotator.check()

    assert (once, _read(log).count("LOG ROTATION FAILED")) == (1, 2)


def test_rotation_resumes_after_the_cause_is_fixed(log):
    rotator = _rotator(log)
    log.write(BIG)
    log.path.parent.chmod(0o500)
    rotator.check()
    log.path.parent.chmod(0o700)

    assert rotator.check() is True
    assert "LOG ROTATION FAILED" in _read(log, ".1")


def test_a_log_renamed_but_not_reopened_is_reopened_on_the_next_check(log, monkeypatch):
    rotator = _rotator(log)
    log.write(BIG)
    real_open = os.open

    def _refuse(path, *args):
        raise OSError(28, "no space")

    monkeypatch.setattr(logrotate.os, "open", _refuse)
    failed = rotator.check()
    monkeypatch.setattr(logrotate.os, "open", real_open)

    assert (failed, rotator.check()) == (False, True)
    log.write("back\n")
    assert _read(log) == "back\n"
    assert "errno 28" in _read(log, ".1")


def test_a_log_that_cannot_even_take_the_warning_does_not_stop_the_monitor(log, monkeypatch):
    rotator = _rotator(log)
    log.write(BIG)
    log.path.parent.chmod(0o500)

    def _full(*args):
        raise OSError(28, "no space")

    monkeypatch.setattr(logrotate.os, "write", _full)
    try:
        outcome = rotator.check()
    except OSError as error:
        outcome = error

    assert outcome is False


@pytest.mark.parametrize("size, lines", [
    (2 * LIMIT, [f"log_bytes={2 * LIMIT}"]),
    (2 * LIMIT + 1, [f"log_bytes={2 * LIMIT + 1}", "log_rotation=OVERDUE"]),
])
def test_status_flags_a_log_that_rotation_left_behind(log, size, lines):
    log.write("x" * size)

    assert logrotate.status_lines(log.path, max_bytes=LIMIT) == lines


def test_status_says_nothing_about_a_log_that_does_not_exist(tmp_path):
    assert logrotate.status_lines(tmp_path / "none.log") == []


WRITER = """
import json, sys
sys.path.insert(0, sys.argv[2])
import logrotate
from pathlib import Path
rotator = logrotate.LogRotator(Path(sys.argv[1]), max_bytes=2000, backups=100)
rotations = 0
for number in range(600):
    stream = sys.stderr if number % 2 else sys.stdout
    stream.write(json.dumps({"n": number, "pad": "z" * 40}) + chr(10))
    if number % 7 == 0:
        rotations += rotator.check()
Path(sys.argv[1]).with_name("rotations").write_text(str(rotations))
"""


@pytest.mark.slow
def test_no_line_is_lost_or_cut_while_the_log_rotates_under_the_writer(tmp_path):
    path = tmp_path / "monitor.log"
    with path.open("a") as stream:
        done = subprocess.run(
            [sys.executable, "-c", WRITER, str(path), str(ADAPTERS)],
            stdout=stream, stderr=stream, timeout=60,
        )

    written = [json.loads(line)["n"] for part in tmp_path.glob("monitor.log*")
               for line in part.read_text().splitlines()]
    assert done.returncode == 0
    assert int((tmp_path / "rotations").read_text()) > 5
    assert sorted(written) == list(range(600))


@pytest.mark.slow
def test_the_status_command_reports_the_log_size(tmp_path):
    data = tmp_path / "data"
    log = data / "codex-monitors" / "codex-monitor" / "monitor.log"
    log.parent.mkdir(parents=True)
    log.write_text("one line\n")

    done = run_child(
        [sys.executable, str(ADAPTERS / "monitor.py"), "--cwd", str(tmp_path), "--status"],
        env={**os.environ, "INTERAGENTS_DATA_DIR": str(data), "INTERAGENTS_NO_REEXEC": "1"},
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["log_bytes=9", "not started"]
