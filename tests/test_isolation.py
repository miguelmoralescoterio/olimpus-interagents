"""The suite must be unable to reach the live bus, and fail closed otherwise."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from bin import discover, shared
from tests import isolation

LIVE = isolation.LIVE_PORT
OTHER_PORT = LIVE + 1


def test_session_runs_outside_the_real_home_and_live_state():
    isolation.require_isolated(os.environ)

    assert Path.home().resolve() != isolation.real_home()
    assert shared.data_dir().resolve() != isolation.live_data_dir()
    assert os.environ["INTERAGENTS_PORT"] != str(LIVE)
    assert os.environ["INTERAGENTS_NO_REEXEC"] == "1"


def test_session_sockets_and_child_processes_are_guarded():
    assert hasattr(socket.socket.connect, "__wrapped__")
    assert hasattr(socket.socket.connect_ex, "__wrapped__")
    assert hasattr(socket.socket.bind, "__wrapped__")
    assert hasattr(subprocess.Popen.__init__, "__wrapped__")
    assert hasattr(os.kill, "__wrapped__")


@pytest.mark.parametrize("env", [
    {},
    {"HOME": ""},
    {"HOME": str(isolation.real_home())},
    {"HOME": "/nonexistent-home", "INTERAGENTS_DATA_DIR": str(isolation.live_data_dir())},
    {"HOME": "/nonexistent-home",
     "INTERAGENTS_DATA_DIR": str(isolation.live_data_dir() / "clients")},
    {"HOME": "/nonexistent-home", "INTERAGENTS_DATA_DIR": str(isolation.real_home())},
    {"HOME": "/nonexistent-home",
     "INTERAGENTS_DATA_DIR": str(isolation.live_data_dir()).upper()},
    {"HOME": "/nonexistent-home", "INTERAGENTS_PORT": str(LIVE)},
    {"HOME": "/nonexistent-home", "CLAUDE_PLUGIN_OPTION_PORT": str(LIVE)},
])
def test_environment_able_to_reach_live_state_is_refused(env):
    with pytest.raises(isolation.IsolationError):
        isolation.require_isolated(env)


def test_throwaway_home_without_data_dir_is_accepted(tmp_path):
    assert isolation.require_isolated({"HOME": str(tmp_path)}) is None


@pytest.mark.parametrize("command", [
    ["python3", "server.py", "--port", str(LIVE)],
    ["python3", "/repo/bin/client.py", "--name", "alpha"],
    ["python3", "/repo/bin/server.py"],
    ["python3", "-m", "bin.server"],
    ["python3", "-m", "bin.client", "--name", "alpha"],
    ["python3", "/repo/bin/client.py", f"--port={LIVE}"],
    ["python3", "send.py", "--url", f"ws://127.0.0.1:{LIVE}/"],
    ["python3", "-c", f"connect(('127.0.0.1', {LIVE}))"],
    f"python3 send.py --port {LIVE}",
])
def test_command_that_would_use_the_live_port_is_refused(command):
    with pytest.raises(isolation.IsolationError):
        isolation.require_safe_command(command)


@pytest.mark.parametrize("command", [
    ["python3", "/repo/bin/client.py", "--port", str(OTHER_PORT)],
    ["python3", "/repo/bin/client.py", f"--port={OTHER_PORT}"],
    ["python3", "/repo/bin/auto_start.py", "--status"],
    ["python3", "-c", f"port = {LIVE}1"],
    f"python3 send.py --port {OTHER_PORT}",
])
def test_command_on_an_isolated_port_is_accepted(command):
    assert isolation.require_safe_command(command) is None


class _RecordingSocket:
    def __init__(self):
        self.calls = []

    def bind(self, address):
        self.calls.append(("bind", address))

    def connect(self, address):
        self.calls.append(("connect", address))

    def connect_ex(self, address):
        self.calls.append(("connect_ex", address))
        return 0


@pytest.fixture
def guarded_socket():
    socket_cls = type("GuardedSocket", (_RecordingSocket,), {})
    isolation.guard_sockets(socket_cls)
    return socket_cls()


@pytest.mark.parametrize("operation", ["bind", "connect", "connect_ex"])
def test_live_port_never_reaches_the_socket(guarded_socket, operation):
    with pytest.raises(isolation.IsolationError):
        getattr(guarded_socket, operation)(("127.0.0.1", LIVE))

    assert guarded_socket.calls == []


@pytest.mark.parametrize("address", [
    ("127.0.0.1", OTHER_PORT), ("127.0.0.1",), "/tmp/unix.sock", 5,
])
def test_other_addresses_pass_through_the_guard(guarded_socket, address):
    guarded_socket.connect(address)

    assert guarded_socket.calls == [("connect", address)]


class _RecordingPopen:
    def __init__(self, args, env=None):
        self.args = args


@pytest.fixture
def guarded_popen():
    popen_cls = type("GuardedPopen", (_RecordingPopen,), {
        "__init__": lambda self, args, env=None: _RecordingPopen.__init__(self, args, env),
    })
    isolation.guard_subprocesses(popen_cls)
    return popen_cls


def test_child_with_the_real_home_is_never_started(guarded_popen):
    with pytest.raises(isolation.IsolationError):
        guarded_popen(["python3", "-V"], env={"HOME": str(isolation.real_home())})


def test_child_inheriting_the_isolated_environment_is_started(guarded_popen):
    child = guarded_popen(["python3", "-V"])

    assert child.args == ["python3", "-V"]


def test_isolated_environment_drops_caller_overrides(tmp_path):
    env = {"INTERAGENTS_NAME": "live", "CLAUDE_PLUGIN_OPTION_PORT": str(LIVE)}

    isolation.isolate_environment(env, tmp_path)

    assert "INTERAGENTS_NAME" not in env
    assert env["HOME"] == str(tmp_path / "home")
    assert env["INTERAGENTS_DATA_DIR"] == str(tmp_path / "data")
    assert env["CLAUDE_PLUGIN_OPTION_PORT"] == env["INTERAGENTS_PORT"] != str(LIVE)


def test_activation_aborts_when_isolation_does_not_take_effect(monkeypatch):
    monkeypatch.setattr(isolation, "isolate_environment", lambda env, root: None)
    monkeypatch.setenv("HOME", str(isolation.real_home()))
    installed = []
    monkeypatch.setattr(isolation, "guard_sockets", installed.append)

    with pytest.raises(isolation.IsolationError):
        isolation.activate()

    assert installed == []


def test_the_suite_cannot_signal_a_process_it_did_not_start():
    # SIGCONT is harmless to a running process, should the guard ever be gone.
    with pytest.raises(isolation.IsolationError):
        os.kill(os.getppid(), signal.SIGCONT)


def test_listener_discovery_never_reads_the_live_state():
    clients = shared.clients_dir().resolve()

    assert isolation.live_data_dir() not in (clients, *clients.parents)
    assert discover.find_listener_state() is None


def _process_with_home(home):
    return lambda pid: SimpleNamespace(environ=lambda: {"HOME": home} if home else {})


def _unreadable(error):
    def process(pid):
        raise error

    return process


@pytest.mark.parametrize("process", [
    _process_with_home(str(isolation.real_home())),
    _process_with_home(None),
    _unreadable(psutil.AccessDenied(4)),
    _unreadable(PermissionError("no")),
])
def test_a_stranger_is_never_signalled(monkeypatch, process):
    monkeypatch.setattr(isolation.psutil, "Process", process)
    sent = []
    fake_os = SimpleNamespace(kill=lambda pid, signum: sent.append(pid))
    isolation.guard_signals(fake_os)

    with pytest.raises(isolation.IsolationError):
        fake_os.kill(999_999, signal.SIGTERM)

    assert sent == []


@pytest.mark.parametrize("pid", [os.getpid(), os.getppid(), 0, -1])
def test_the_runner_and_process_groups_are_never_signalled(monkeypatch, pid):
    monkeypatch.setattr(isolation.psutil, "Process", _process_with_home("/nonexistent-home"))

    with pytest.raises(isolation.IsolationError):
        isolation.require_safe_signal(pid, signal.SIGTERM)


@pytest.mark.parametrize("process", [
    _process_with_home("/nonexistent-home"),
    _unreadable(psutil.NoSuchProcess(4)),
])
def test_isolated_or_gone_processes_may_be_signalled(monkeypatch, process):
    monkeypatch.setattr(isolation.psutil, "Process", process)

    assert isolation.require_safe_signal(999_999, signal.SIGTERM) is None


def test_probing_whether_a_stranger_is_alive_is_allowed():
    assert isolation.require_safe_signal(os.getppid(), 0) is None


def test_a_child_started_by_the_suite_may_be_stopped(monkeypatch):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(isolation.psutil, "Process", _unreadable(psutil.AccessDenied(4)))

    os.kill(child.pid, signal.SIGTERM)

    assert child.wait(timeout=10) == -signal.SIGTERM
