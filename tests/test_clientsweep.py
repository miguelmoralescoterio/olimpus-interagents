"""The sweep of `clients/`: what it deletes, what it never deletes and what it
leaves written. Everything happens in a temporary directory; the live and dead
processes are real ones started by the test."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import sys

import psutil
import pytest

from bin import client, clientsweep, maintenance, shared, storage
from bin.server import CLIENTS_SWEEP_ENV, Server

OLD = 1_000_000.0  # a cursor mtime far past the margin
HOLD_LOCK = (
    "import fcntl, os, sys\n"
    "fd = os.open(sys.argv[1], os.O_WRONLY)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.fixture
def clients(tmp_data_dir):
    directory = shared.clients_dir()
    directory.mkdir(parents=True)
    return directory


@pytest.fixture
def children():
    started = []

    def _start(code="import sys; sys.stdin.read()", *args):
        child = subprocess.Popen(
            [sys.executable, "-c", code, *args], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True)
        started.append(child)
        return child

    yield _start
    for child in started:
        child.stdin.close()
        child.stdout.close()
        child.wait(timeout=10)


@pytest.fixture
def dead_pid():
    def _pid():
        child = subprocess.Popen([sys.executable, "-c", ""])
        child.wait(timeout=10)
        return child.pid

    return _pid


def _put(directory, name, content="", *, mtime=None):
    path = directory / name
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _session(directory, key, session_id, listener_pid):
    return _put(directory, f"{key}.session",
                {"session_id": session_id, "listener_pid": listener_pid})


def _identity(directory, key, session_id, started):
    return _put(directory, f"{key}.identity", {
        "name": "milk", "session_id": session_id, "label": "claude", "port": 1,
        "started": started})


def _agent(directory, key, session_id, *, listener_pid, started=None):
    """Everything a listener leaves behind, with an old cursor."""
    _session(directory, key, session_id, listener_pid)
    _identity(directory, key, session_id, started)
    _put(directory, f"{key}.lock")
    _put(directory, f"{session_id}.cursor", "0\n", mtime=OLD)


def _names(directory):
    return sorted(p.name for p in directory.iterdir())


def _everything(key, session_id):
    return sorted([
        f"{key}.identity", f"{key}.lock", f"{key}.session", f"{session_id}.cursor"])


def test_a_dead_agent_leaves_nothing_behind(clients, dead_pid):
    key = dead_pid()
    _agent(clients, key, "sid-dead", listener_pid=dead_pid())

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == []
    assert dict(report.removed) == {
        ".session": 1, ".identity": 1, ".lock": 1, ".cursor": 1}


def test_a_dry_run_counts_the_same_and_deletes_nothing(clients, dead_pid):
    key = dead_pid()
    _agent(clients, key, "sid-dead", listener_pid=dead_pid())

    report = clientsweep.sweep(delete=False)

    assert (report.total, report.names) == (4, [])
    assert _names(clients) == _everything(key, "sid-dead")


def test_the_agent_that_joined_and_is_still_running_keeps_its_files(
    clients, children, dead_pid,
):
    key = children().pid
    _agent(clients, key, "sid-live", listener_pid=dead_pid(),
           started=psutil.Process(key).create_time())

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == _everything(key, "sid-live")
    assert (report.total, report.reused) == (0, 0)


def test_a_pid_now_used_by_another_process_does_not_protect_old_files(
    clients, children, dead_pid,
):
    key = children().pid
    _agent(clients, key, "sid-old", listener_pid=dead_pid(),
           started=psutil.Process(key).create_time() - 100)

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == []
    assert report.reused == 1


@pytest.mark.parametrize("suffix", [".lock", ".session"])
def test_a_live_pid_without_a_join_date_proves_nothing(clients, children, dead_pid, suffix):
    key = children().pid
    _put(clients, f"{key}{suffix}", {"session_id": "sid", "listener_pid": dead_pid()})

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == [f"{key}{suffix}"]
    assert report.total == 0


@pytest.mark.parametrize("reused_pid", [False, True])
def test_a_listener_still_running_after_its_agent_died_keeps_everything(
    clients, children, dead_pid, reused_pid,
):
    listener = children().pid
    key = children().pid if reused_pid else dead_pid()
    _agent(clients, key, "sid-orphan", listener_pid=listener,
           started=psutil.Process(key).create_time() - 100 if reused_pid else None)

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == _everything(key, "sid-orphan")
    assert report.total == 0


def test_a_lock_held_by_another_process_keeps_everything(clients, children, dead_pid):
    key = dead_pid()
    _agent(clients, key, "sid-locked", listener_pid=dead_pid())
    holder = children(HOLD_LOCK, str(clients / f"{key}.lock"))
    assert holder.stdout.readline() == "held\n"

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == _everything(key, "sid-locked")
    assert (report.total, report.unverifiable) == (0, 0)


@pytest.mark.parametrize("content", ["{", "[]", "{}"])
def test_an_unreadable_session_is_kept_and_no_cursor_is_called_an_orphan(
    clients, dead_pid, content,
):
    key = dead_pid()
    _put(clients, f"{key}.session", content)
    _put(clients, "sid-unknown.cursor", "0\n", mtime=OLD)

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == [f"{key}.session", "sid-unknown.cursor"]
    assert report.unreadable == 1


def test_an_unreadable_identity_of_a_live_pid_is_kept_and_not_called_reused(
    clients, children,
):
    key = children().pid
    _put(clients, f"{key}.identity", "{")

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == [f"{key}.identity"]
    assert (report.reused, report.unreadable) == (0, 1)


def test_a_session_without_a_listener_pid_is_not_proof_of_death(clients, dead_pid):
    key = dead_pid()
    _put(clients, f"{key}.session", {"session_id": "sid"})

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == [f"{key}.session"]
    assert report.unverifiable == 1


def test_a_young_orphan_cursor_waits(clients):
    now = OLD + clientsweep.CURSOR_MIN_AGE_S
    _put(clients, "young.cursor", mtime=OLD)
    _put(clients, "older.cursor", mtime=OLD - 1)

    clientsweep.sweep(delete=True, now=now)

    assert _names(clients) == ["young.cursor"]


def test_a_cursor_born_during_the_sweep_survives(clients, dead_pid, monkeypatch):
    _put(clients, f"{dead_pid()}.lock")
    real = clientsweep._sweep_key

    def born_meanwhile(*args):
        _put(clients, "born.cursor", mtime=OLD)
        return real(*args)

    monkeypatch.setattr(clientsweep, "_sweep_key", born_meanwhile)

    clientsweep.sweep(delete=True)

    assert _names(clients) == ["born.cursor"]


def test_a_dead_key_without_a_lock_file_is_still_swept(clients, dead_pid):
    _session(clients, dead_pid(), "sid", dead_pid())

    clientsweep.sweep(delete=True)

    assert _names(clients) == []


def test_a_listener_that_leaves_during_the_sweep_is_not_an_unreadable_file(
    clients, children, monkeypatch,
):
    key = children().pid
    session = _session(clients, key, "sid", key)
    _put(clients, "orphan.cursor", mtime=OLD)

    def leaves_meanwhile(*args):
        session.unlink()
        return "alive", None

    monkeypatch.setattr(clientsweep, "_verdict", leaves_meanwhile)

    report = clientsweep.sweep(delete=True)

    assert (report.unreadable, _names(clients)) == (0, [])


@pytest.mark.parametrize("error, kept, unverifiable", [
    (OSError("odd"), True, 1),
    (OverflowError(), True, 1),
    (PermissionError(), True, 0),  # it exists and belongs to somebody else
])
def test_only_no_such_process_is_proof_of_death(
    clients, monkeypatch, error, kept, unverifiable,
):
    def kill(pid, signal):
        raise error

    monkeypatch.setattr(clientsweep.os, "kill", kill)
    _put(clients, "4242.lock")

    report = clientsweep.sweep(delete=True)

    assert (_names(clients) == ["4242.lock"], report.unverifiable) == (kept, unverifiable)


def test_a_pid_that_would_signal_a_group_is_never_probed(clients):
    _put(clients, "0.lock")

    report = clientsweep.sweep(delete=True)

    assert (_names(clients), report.unverifiable) == (["0.lock"], 1)


def test_files_the_sweep_does_not_know_are_left_alone(clients):
    _put(clients, "notes.lock")
    _put(clients, "7.session.abc.tmp")

    assert clientsweep.sweep(delete=True).total == 0
    assert _names(clients) == ["7.session.abc.tmp", "notes.lock"]


@pytest.mark.parametrize("target, error", [
    ("open", PermissionError()), ("flock", OSError(5, "io")),
])
def test_a_lock_that_cannot_be_tested_keeps_the_key(
    clients, dead_pid, monkeypatch, target, error,
):
    key = dead_pid()
    _put(clients, f"{key}.lock")

    def fail(*args):
        raise error

    monkeypatch.setattr(
        clientsweep.os if target == "open" else clientsweep.fcntl, target, fail)

    report = clientsweep.sweep(delete=True)

    assert (_names(clients), report.unverifiable) == ([f"{key}.lock"], 1)


def test_a_file_that_will_not_go_is_counted_and_keeps_its_cursor(
    clients, dead_pid, monkeypatch,
):
    key = dead_pid()
    _agent(clients, key, "sid-stuck", listener_pid=dead_pid())
    real = type(clients).unlink

    def unlink(path, *args, **kwargs):
        if path.suffix == ".session":
            raise PermissionError()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(clients), "unlink", unlink)

    report = clientsweep.sweep(delete=True)

    assert _names(clients) == [f"{key}.session", "sid-stuck.cursor"]
    assert report.failed == 1


def test_a_file_already_gone_is_not_a_failure(clients, dead_pid, monkeypatch):
    _put(clients, f"{dead_pid()}.lock")

    def unlink(path, *args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(type(clients), "unlink", unlink)

    assert clientsweep.sweep(delete=True).failed == 0


@pytest.mark.parametrize("error, unverifiable", [
    (FileNotFoundError(), 0), (PermissionError(), 1),
])
def test_a_cursor_that_cannot_be_dated_is_not_deleted(
    clients, monkeypatch, error, unverifiable,
):
    _put(clients, "odd.cursor", mtime=OLD)
    real = type(clients).stat

    def stat(path, *args, **kwargs):
        if path.suffix == ".cursor":
            raise error
        return real(path, *args, **kwargs)

    monkeypatch.setattr(type(clients), "stat", stat)

    report = clientsweep.sweep(delete=True)

    monkeypatch.undo()
    assert (report.total, report.unverifiable) == (0, unverifiable)


def test_there_is_nothing_to_do_before_any_listener(tmp_data_dir):
    assert clientsweep.sweep(delete=True).total == 0


class TestTrail:
    @pytest.fixture
    def store(self, tmp_data_dir):
        opened = storage.SqliteMessageStore.open()
        yield opened
        opened.close()

    @staticmethod
    def _rows(store):
        return [tuple(r) for r in store.connection.execute(
            "select code, count, detail from events where kind = 'clients_sweep' order by id")]

    def test_the_trail_says_what_went_and_what_stayed(self, clients, store, dead_pid, caplog):
        key = dead_pid()
        _put(clients, f"{key}.lock")
        _put(clients, "0.lock")

        with caplog.at_level(logging.INFO, logger="interagents.clientsweep"):
            clientsweep.sweep_and_record(store)

        zero = "cursor=0,lock=0,session=0,identity=0,kept=0,unverifiable=0,reused=0,failed=0"
        one = "cursor=0,lock=1,session=0,identity=0,kept=1,unverifiable=1,reused=0,failed=0"
        assert self._rows(store) == [("started", 0, zero), ("ok", 1, one)]
        assert f"clients sweep removed {key}.lock" in caplog.messages

    def test_nothing_is_deleted_if_the_start_cannot_be_written(
        self, clients, store, dead_pid, monkeypatch,
    ):
        key = dead_pid()
        _put(clients, f"{key}.lock")

        def fail(event):
            raise OSError("disk full")

        monkeypatch.setattr(store, "record_event", fail)

        with pytest.raises(OSError, match="disk full"):
            clientsweep.sweep_and_record(store)

        assert _names(clients) == [f"{key}.lock"]

    def test_a_sweep_that_breaks_is_written_as_failed(self, clients, store, monkeypatch):
        def broken(**kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(clientsweep, "sweep", broken)

        with pytest.raises(RuntimeError, match="boom"):
            clientsweep.sweep_and_record(store)

        assert [r[0] for r in self._rows(store)] == ["started", "failed"]

    def test_a_file_that_stayed_makes_the_cycle_failed(
        self, clients, store, dead_pid, monkeypatch,
    ):
        _put(clients, f"{dead_pid()}.lock")

        def unlink(path, *args, **kwargs):
            raise PermissionError()

        monkeypatch.setattr(type(clients), "unlink", unlink)

        clientsweep.sweep_and_record(store)

        assert [r[0] for r in self._rows(store)] == ["started", "failed"]

    @pytest.mark.parametrize("value", [None, "", "0", "true"])
    def test_the_server_deletes_nothing_unless_the_toggle_is_1(
        self, clients, store, dead_pid, monkeypatch, value,
    ):
        key = dead_pid()
        _put(clients, f"{key}.lock")
        monkeypatch.delenv(CLIENTS_SWEEP_ENV, raising=False)
        if value is not None:
            monkeypatch.setenv(CLIENTS_SWEEP_ENV, value)
        server = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
        server._store = store

        server._sweep_clients_once()

        assert (_names(clients), self._rows(store)) == ([f"{key}.lock"], [])

    def test_the_server_sweeps_when_the_toggle_is_on(
        self, clients, store, dead_pid, monkeypatch, caplog,
    ):
        _put(clients, f"{dead_pid()}.lock")
        monkeypatch.setenv(CLIENTS_SWEEP_ENV, "1")
        server = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
        server._store = store

        with caplog.at_level(logging.INFO, logger="interagents.server"):
            server._sweep_clients_once()

        assert _names(clients) == []
        assert any(m.startswith("clients sweep: cursor=0,lock=1,") for m in caplog.messages)

    def test_a_failed_sweep_does_not_stop_the_server(
        self, clients, store, monkeypatch, caplog,
    ):
        monkeypatch.setenv(CLIENTS_SWEEP_ENV, "1")

        def broken(_store):
            raise RuntimeError("boom")

        monkeypatch.setattr(clientsweep, "sweep_and_record", broken)
        server = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
        server._store = store

        server._sweep_clients_once()

        assert "clients sweep failed, will retry: RuntimeError" in caplog.messages

    def test_the_command_only_describes_without_yes(
        self, clients, store, dead_pid, capsys,
    ):
        key = dead_pid()
        _put(clients, f"{key}.lock")

        assert maintenance.main(["clean-clients"]) == 0

        assert "dry run: would delete 1: cursor=0,lock=1," in capsys.readouterr().out
        assert (_names(clients), self._rows(store)) == ([f"{key}.lock"], [])

    def test_the_command_deletes_with_yes(self, clients, store, dead_pid, capsys):
        _put(clients, f"{dead_pid()}.lock")

        assert maintenance.main(["clean-clients", "--yes"]) == 0

        assert "clean-clients: deleted=1: cursor=0,lock=1," in capsys.readouterr().out
        assert _names(clients) == []

    def test_the_command_reports_a_sweep_that_stopped(
        self, clients, store, monkeypatch, capsys,
    ):
        def broken(_store):
            raise RuntimeError("boom")

        monkeypatch.setattr(clientsweep, "sweep_and_record", broken)

        assert maintenance.main(["clean-clients", "--yes"]) == 1
        assert "clean-clients stopped: RuntimeError" in capsys.readouterr().err

    def test_the_command_exits_1_when_a_file_stayed(
        self, clients, store, dead_pid, monkeypatch,
    ):
        _put(clients, f"{dead_pid()}.lock")

        def unlink(path, *args, **kwargs):
            raise PermissionError()

        monkeypatch.setattr(type(clients), "unlink", unlink)

        assert maintenance.main(["clean-clients", "--yes"]) == 1


class TestListenerLock:
    def test_a_lock_deleted_before_it_was_taken_is_taken_again(self, clients, monkeypatch):
        path = shared.client_lock_path(77)
        real = fcntl.flock
        calls = []

        def flock(fd, operation):
            real(fd, operation)
            calls.append(fd)
            if len(calls) == 1:
                path.unlink()  # what the sweep did meanwhile

        monkeypatch.setattr(client.fcntl, "flock", flock)

        fd = client._acquire_ppid_lock(77)
        try:
            assert len(calls) == 2
            assert os.fstat(fd).st_ino == path.stat().st_ino
        finally:
            os.close(fd)

    def test_a_lock_that_fails_for_another_reason_is_not_read_as_already_held(
        self, clients, monkeypatch,
    ):
        def flock(fd, operation):
            raise OSError(5, "io")

        monkeypatch.setattr(client.fcntl, "flock", flock)

        with pytest.raises(OSError, match="io"):
            client._acquire_ppid_lock(78)
