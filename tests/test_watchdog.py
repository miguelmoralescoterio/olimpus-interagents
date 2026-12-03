"""The watchdog: its pass over a fake snapshot store, and the CLI against a
private server on a free port."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bin import bootstrap, launchd, shared, spawn, storage, vigil, watchdog
from bin.ports import SnapshotError, StoreConfigError
from bin.server import Server

SUPERVISORS = Path(__file__).resolve().parent.parent / "docs" / "supervisors"
# Read before the suite replaces it.
SUPERVISOR_AT_IMPORT = spawn.supervisor_owns
POLICY = vigil.Policy(verify_every_s=1800, stale_after_s=5400, keep=3)
UP = vigil.Probe(up=True, pid=100)
DOWN = vigil.Probe(up=False)


class FakeSnapshots:
    def __init__(self, *, take_fails=False, healthy=True):
        self.files, self.good, self.checked = [], set(), []
        self.take_fails, self.healthy = take_fails, healthy

    def take(self, stamp):
        if self.take_fails:
            raise SnapshotError("disk full")
        self.files.append(stamp)
        return stamp

    def names(self):
        return sorted(self.files)

    def is_verified(self, name):
        return name in self.good

    def verify(self, name):
        self.checked.append(name)
        if self.healthy:
            self.good.add(name)
        return self.healthy

    def remove(self, name):
        self.files.remove(name)
        self.good.discard(name)


def _passes(store, times, *, previous=None, probe=UP, policy=POLICY):
    """Run one pass per instant; return the last state and every pass's events."""
    state, seen = previous or {}, []
    for now in times:
        state, events = vigil.run_once(
            previous=state, probe=probe, snapshots=store, now=now,
            stamp=f"{now:08d}", policy=policy,
        )
        seen.append([e["event"] for e in events])
    return state, seen


class TestServerEvents:
    @pytest.mark.parametrize("previous, probe, expected", [
        ({}, UP, []),
        ({}, DOWN, [{"event": "server_down"}]),
        ({"up": True, "pid": 100}, DOWN, [{"event": "server_down"}]),
        ({"up": False}, DOWN, []),
        ({"up": False}, UP, [{"event": "server_up", "pid": 100}]),
        ({"up": True, "pid": 100}, UP, []),
        ({"up": True, "pid": 7}, UP,
         [{"event": "server_restarted", "pid": 100, "previous_pid": 7}]),
    ])
    def test_only_changes_are_reported(self, previous, probe, expected):
        assert vigil.server_events(previous, probe) == expected


class TestBackupsInAPass:
    def test_a_snapshot_that_was_not_written_is_not_reported_as_done(self):
        state, events = _passes(FakeSnapshots(take_fails=True), [0])

        assert events == [["backup_failed"]]
        assert state["backup_ok"] is False
        assert "last_backup" not in state

    def test_the_newest_snapshot_is_verified_once_per_period(self):
        store = FakeSnapshots()

        state, events = _passes(store, [0, 120, 1799, 1800])

        assert store.checked == ["00000000", "00001800"]
        assert events == [["backup_verified"], [], [], ["backup_verified"]]
        assert state["last_verified"] == "00001800"
        assert state["last_backup"] == "00001800"
        assert state["backup_ok"] is True

    def test_a_corrupt_snapshot_never_counts_and_the_next_one_is_checked(self):
        store = FakeSnapshots(healthy=False)

        state, events = _passes(store, [0, 120])

        assert events == [["backup_corrupt"], ["backup_corrupt"]]
        assert "verified_at" not in state and "last_verified" not in state

    def test_nothing_is_checked_when_there_is_no_snapshot(self):
        store = FakeSnapshots(take_fails=True)

        _passes(store, [0])

        assert store.checked == []

    def test_the_newest_ones_and_the_last_verified_are_kept(self):
        store = FakeSnapshots()

        _passes(store, [0, 120, 240, 360, 480])

        assert store.names() == ["00000000", "00000240", "00000360", "00000480"]
        assert store.good == {"00000000"}


class TestStaleVerifiedSnapshot:
    def test_it_is_reported_once_when_checks_start_failing(self):
        store = FakeSnapshots()
        state, _ = _passes(store, [0])
        store.healthy = False

        state, events = _passes(store, [5400], previous=state)
        assert (state["stale"], events) == (False, [["backup_corrupt"]])

        state, events = _passes(store, [5401, 5521], previous=state)

        assert events == [["backup_corrupt", "verified_backup_stale"], ["backup_corrupt"]]
        assert state["stale"] is True

    def test_the_report_names_the_age_and_the_snapshot_left(self):
        store = FakeSnapshots()
        state, _ = _passes(store, [0])
        store.take_fails = True

        _, events = vigil.run_once(
            previous=state, probe=UP, snapshots=store, now=6000, stamp="x", policy=POLICY,
        )

        assert events[-1] == {
            "event": "verified_backup_stale", "age_s": 6000, "last_verified": "00000000",
        }

    def test_never_having_verified_one_ages_from_the_first_pass(self):
        store = FakeSnapshots(take_fails=True)

        state, events = _passes(store, [1000, 6400, 6401])

        assert events == [["backup_failed"], ["backup_failed"],
                          ["backup_failed", "verified_backup_stale"]]
        assert state["first_pass_at"] == 1000

    def test_losing_the_verified_snapshot_is_stale_at_once(self):
        store = FakeSnapshots()
        state, _ = _passes(store, [0])
        store.files, store.good, store.take_fails = [], set(), True

        _, events = vigil.run_once(
            previous=state, probe=UP, snapshots=store, now=60, stamp="x", policy=POLICY,
        )

        assert events[-1] == {"event": "verified_backup_stale", "age_s": 60,
                              "last_verified": None}

    def test_a_new_verification_clears_it(self):
        store = FakeSnapshots(take_fails=True)
        state, _ = _passes(store, [0, 6000])
        assert state["stale"] is True
        store.take_fails = False

        state, events = _passes(store, [6120], previous=state)

        assert (state["stale"], events) == (False, [["backup_verified"]])


def _printout(*arguments):
    block = "".join(f"\t\t{a}\n" for a in arguments)
    return (f"gui/501/{launchd.LABEL} = {{\n\tstate = running\n"
            f"\targuments = {{\n{block}\t}}\n\tpid = 1\n}}\n")


JOB = _printout("/venv/python", "/repo/bin/server.py", "--host", "127.0.0.1",
                "--port", "9474", "--idle-shutdown-minutes", "0")


def _launchctl(monkeypatch, *, stdout=JOB, returncode=0, raises=None, platform="darwin"):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if raises is not None:
            raise raises
        return SimpleNamespace(returncode=returncode, stdout=stdout)

    monkeypatch.setattr(launchd.sys, "platform", platform)
    monkeypatch.setattr(launchd.subprocess, "run", run)
    return calls


class TestLaunchdOwnership:
    @pytest.mark.parametrize("host, port, expected", [
        ("127.0.0.1", 9474, True), ("localhost", 9474, True),
        ("127.0.0.1", 9475, False), ("0.0.0.0", 9474, False),
    ])
    def test_the_job_owns_only_its_own_endpoint(self, monkeypatch, host, port, expected):
        calls = _launchctl(monkeypatch)

        assert launchd.manages(host, port, 9474) is expected
        assert calls == [["launchctl", "print", f"gui/{os.getuid()}/{launchd.LABEL}"]]

    def test_a_job_without_flags_serves_the_defaults(self, monkeypatch):
        _launchctl(monkeypatch, stdout=_printout("/venv/python", "/repo/bin/server.py"))

        assert launchd.manages("127.0.0.1", 7000, 7000) is True
        assert launchd.manages("127.0.0.1", 7001, 7000) is False

    @pytest.mark.parametrize("answer", [
        {"returncode": 113}, {"stdout": "state = running\n"},
        {"stdout": "arguments = {\n"}, {"raises": OSError("no launchctl")},
        {"platform": "linux"},
    ])
    def test_without_a_loaded_job_nobody_owns_it(self, monkeypatch, answer):
        _launchctl(monkeypatch, **answer)

        assert launchd.manages("127.0.0.1", 9474, 9474) is False

    def test_an_unanswered_query_is_not_taken_as_free_to_spawn(self, monkeypatch):
        _launchctl(monkeypatch, raises=subprocess.TimeoutExpired("launchctl", 5))

        assert launchd.manages("127.0.0.1", 9474, 9474) is True


class TestClientsDoNotSpawnNextToLaunchd:
    def test_ownership_is_asked_to_launchd(self):
        assert SUPERVISOR_AT_IMPORT is launchd.manages

    @pytest.mark.parametrize("comes_up", [True, False])
    def test_it_waits_for_the_supervised_server(self, monkeypatch, free_port, comes_up):
        asked, spawned, waited = [], [], []
        monkeypatch.setattr(spawn, "supervisor_owns", lambda *a: asked.append(a) or True)
        monkeypatch.setattr(
            spawn.subprocess, "Popen",
            lambda *a, **k: spawned.append(a) or SimpleNamespace(pid=1),
        )
        monkeypatch.setattr(
            spawn, "wait_for_server", lambda *a, **k: waited.append(a) or comes_up,
        )

        assert spawn.ensure_server_running(port=free_port) is comes_up
        assert spawned == []
        assert waited == [("127.0.0.1", free_port)]
        assert asked == [("127.0.0.1", free_port, shared.DEFAULT_PORT)]

    def test_without_the_job_it_still_spawns(self, monkeypatch, tmp_data_dir, free_port):
        spawned = []
        monkeypatch.setattr(
            spawn.subprocess, "Popen",
            lambda command, **k: spawned.append(command) or SimpleNamespace(pid=1),
        )
        monkeypatch.setattr(spawn, "wait_for_server", lambda *a, **k: True)

        assert spawn.ensure_server_running(port=free_port) is True
        assert len(spawned) == 1


@pytest.fixture
async def server(tmp_data_dir, free_port):
    shared.secure_dir(tmp_data_dir)
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
    task = asyncio.create_task(srv.serve())
    await srv.wait_ready()
    yield free_port
    srv.stop()
    await asyncio.wait_for(task, timeout=5.0)


async def _watch(port, *argv):
    return await asyncio.to_thread(watchdog.main, ["--port", str(port), *argv])


def _log():
    return [json.loads(line) for line in watchdog.log_path().read_text().splitlines()]


def _state():
    assert watchdog.state_path().is_file(), "the pass left no state"
    return json.loads(watchdog.state_path().read_text())


class TestWatchdogCommand:
    async def test_a_healthy_pass_leaves_a_verified_snapshot(self, server, capsys):
        assert await _watch(server) == 0

        name = _state()["last_verified"]
        assert (_state()["up"], _state()["pid"]) == (True, os.getpid())
        assert bootstrap.open_snapshots().names() == [name]
        assert bootstrap.open_snapshots().is_verified(name)
        assert [e["event"] for e in _log()] == ["backup_verified"]
        assert json.loads(capsys.readouterr().out)["name"] == name

    async def test_a_server_that_is_gone_is_recorded_and_fails_the_run(
        self, server, free_port,
    ):
        await _watch(server)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed_port = probe.getsockname()[1]

        assert await _watch(closed_port) == 1
        assert await _watch(closed_port) == 1, "still down: the run keeps failing"

        assert _log()[-1]["event"] == "server_down"
        assert _state()["up"] is False

    async def test_a_restart_between_passes_is_recorded(self, server):
        await _watch(server)
        watchdog.state_path().write_text(json.dumps(dict(_state(), pid=1)))

        assert await _watch(server) == 0

        assert _log()[-1]["event"] == "server_restarted"
        assert _log()[-1]["previous_pid"] == 1

    async def test_a_stale_verified_snapshot_keeps_failing_the_run(self, server):
        await _watch(server, "--stale-after-seconds", "0", "--verify-every-seconds", "9999")

        first = await _watch(
            server, "--stale-after-seconds", "0", "--verify-every-seconds", "9999")
        second = await _watch(
            server, "--stale-after-seconds", "0", "--verify-every-seconds", "9999")

        assert (first, second) == (1, 1)
        assert [e["event"] for e in _log()].count("verified_backup_stale") == 1

    @pytest.mark.parametrize("content", ["not json", "[1]"])
    async def test_a_damaged_state_file_is_started_over(self, server, content):
        watchdog.state_path().write_text(content)

        assert await _watch(server) == 0
        assert _state()["up"] is True

    async def test_a_port_that_accepts_but_never_answers_is_down(
        self, tmp_data_dir, monkeypatch,
    ):
        monkeypatch.setattr(watchdog, "PROBE_TIMEOUT_S", 0.2)
        with socket.socket() as mute:
            mute.bind(("127.0.0.1", 0))
            mute.listen()

            result = await asyncio.to_thread(
                watchdog.probe, "127.0.0.1", mute.getsockname()[1])

        assert result == vigil.Probe(up=False)

    async def test_without_a_pidfile_the_server_is_up_with_no_pid(self, server):
        shared.pidfile_path(server, "127.0.0.1").unlink()

        assert await asyncio.to_thread(watchdog.probe, "127.0.0.1", server) == vigil.Probe(
            up=True, pid=None)

    def test_the_script_runs_as_launchd_runs_it(self, tmp_data_dir, free_port):
        result = subprocess.run(
            [sys.executable, watchdog.__file__, "--port", str(free_port)],
            capture_output=True, text=True, timeout=30,
        )

        assert result.returncode == 1, result.stderr
        assert [json.loads(line)["event"] for line in result.stdout.splitlines()] == [
            "server_down", "backup_failed"]

    def test_keeping_no_snapshot_is_refused(self, capsys, tmp_data_dir, free_port):
        with pytest.raises(SystemExit) as stop:
            watchdog.main(["--port", str(free_port), "--keep", "0"])

        assert stop.value.code == 2
        assert "--keep must be at least 1" in capsys.readouterr().err

    def test_a_misconfigured_store_is_not_snapshotted(self, monkeypatch):
        monkeypatch.setenv(bootstrap.STORE_ENV, "postgres")

        with pytest.raises(StoreConfigError):
            bootstrap.open_snapshots()

    def test_snapshots_are_taken_from_the_live_database_into_the_data_dir(
        self, tmp_data_dir,
    ):
        store = bootstrap.open_snapshots()

        assert (store.source, store.directory) == (storage.db_path(), tmp_data_dir / "backups")


def _plist(name):
    with open(SUPERVISORS / f"{name}.plist", "rb") as stream:
        return plistlib.load(stream)


class TestVersionedJobs:
    def test_the_server_job_is_the_one_clients_look_for(self):
        job = _plist(launchd.LABEL)
        args = job["ProgramArguments"]

        assert job["Label"] == launchd.LABEL
        assert job["KeepAlive"] is True
        assert args[args.index("--idle-shutdown-minutes") + 1] == "0"
        assert launchd._serves(args, "127.0.0.1", shared.DEFAULT_PORT, shared.DEFAULT_PORT)

    def test_the_watchdog_job_runs_every_two_minutes_with_the_documented_defaults(self):
        job = _plist("local.olimpus.interagents.watchdog")
        args = watchdog._arguments(job["ProgramArguments"][2:])

        assert job["StartInterval"] == 120
        assert job["ProgramArguments"][1].endswith("/bin/watchdog.py")
        assert (args.verify_every_seconds, args.stale_after_seconds, args.keep) == (
            1800, 5400, 3)
        assert args.port == shared.DEFAULT_PORT
