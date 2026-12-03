"""A listener has to outlive a restart of the bus, however long it takes, and
must still never hand the token to a listener that cannot prove it is the bus."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest
import websockets

from bin import client as client_mod
from bin import shared, spawn
from tests.conftest import SKILL_DIR

AGENTS = ("luffy", "milk", "killua")
SUPERVISED_CLIENT = (
    "import sys; sys.path.insert(0, sys.argv.pop(1))\n"
    "from bin import client, spawn\n"
    "spawn.supervisor_owns = lambda *a: True\n"
    "sys.exit(client.main())\n"
)


def _until(condition, what, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert condition(), f"timed out waiting for {what}"


def _server(port):
    proc = subprocess.Popen(
        [sys.executable, str(SKILL_DIR / "bin" / "server.py"), "--port", str(port),
         "--idle-shutdown-minutes", "5"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _until(lambda: spawn.is_server_up("127.0.0.1", port), "the server to listen")
    return proc


@pytest.mark.slow
def test_three_listeners_come_back_by_themselves_after_the_bus_is_gone(
    tmp_data_dir, tmp_path, free_port,
):
    shared.secure_dir(tmp_data_dir)
    server = _server(free_port)
    outputs = {name: tmp_path / f"{name}.out" for name in AGENTS}
    listeners = []
    try:
        for key, name in enumerate(AGENTS, start=700001):
            with outputs[name].open("w") as out:
                listeners.append(subprocess.Popen(
                    [sys.executable, "-u", "-c", SUPERVISED_CLIENT, str(SKILL_DIR),
                     "--name", name, "--port", str(free_port)],
                    stdout=out, stderr=subprocess.STDOUT,
                    env={**os.environ, "INTERAGENTS_PPID_OVERRIDE": str(key)},
                ))
            _until(lambda: shared.client_session_path(key).exists(), f"{name} to connect")

        def said(text, times):
            return all(path.read_text().count(text) >= times for path in outputs.values())

        # A clean stop and then a kill, which leaves its pidfile behind.
        for round_, how in enumerate((signal.SIGTERM, signal.SIGKILL), start=1):
            server.send_signal(how)
            server.wait(timeout=20)
            # Said only after the whole wait for a supervised server ran out.
            _until(lambda: said("nobody is listening", round_), "every listener to notice")
            server = _server(free_port)
            _until(lambda: said("[interagents] reconnected", round_), "every reconnection")

        assert [p.poll() for p in listeners] == [None] * len(AGENTS)
        for path in outputs.values():
            assert path.read_text().count("nobody is listening") == len((1, 2))
            assert "held by something" not in path.read_text()
    finally:
        for proc in (*listeners, server):
            proc.kill()
            proc.wait(timeout=20)


@pytest.fixture
def quick_backoff(monkeypatch):
    """Short waits, and the jitter of each one recorded: it follows the backoff."""
    jitters = []

    def no_jitter(low, high):
        jitters.append(high)
        return 0

    monkeypatch.setattr(shared, "RECONNECT_BACKOFF_MIN_S", 0.01)
    monkeypatch.setattr(shared, "RECONNECT_BACKOFF_MAX_S", 0.04)
    monkeypatch.setattr(client_mod.random, "uniform", no_jitter)
    return jitters


async def _retry_for_a_while(listener, jitters, attempts=4):
    task = asyncio.create_task(listener.run())
    clock = asyncio.get_running_loop()
    deadline = clock.time() + 10
    while len(jitters) < attempts and not task.done() and clock.time() < deadline:
        await asyncio.sleep(0.01)
    still_running = not task.done()
    listener.stop()
    await asyncio.wait([task], timeout=10)
    return still_running and task.exception() is None


def _backs_off(jitters):
    expected = [wait * shared.RECONNECT_JITTER_FRAC for wait in (0.01, 0.02, 0.04, 0.04)]
    return jitters[:len(expected)] == pytest.approx(expected)


class _Squatter:
    """Something else holding the port; keeps whatever anybody sends it."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.received, self.connections = b"", 0
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._serve)
        self._thread.start()

    def _serve(self):
        while not self._done.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            self.connections += 1
            with conn:
                conn.settimeout(0.5)
                try:
                    self.received += conn.recv(65536)
                except OSError:
                    pass

    def close(self):
        self._done.set()
        self._thread.join(timeout=5)
        self.sock.close()


async def test_a_foreign_listener_never_gets_the_token_and_is_named(
    tmp_data_dir, quick_backoff, capsys,
):
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    squatter = _Squatter()
    try:
        listener = client_mod.Client(port=squatter.port, name="luffy", ppid=700101)

        still_running = await _retry_for_a_while(listener, quick_backoff)
    finally:
        squatter.close()

    out = capsys.readouterr().out
    assert still_running
    assert squatter.connections > 0
    assert squatter.received == b""
    assert token not in out
    assert out.count("held by something that does not prove it is bin/server.py") == 1
    assert "nobody is listening" not in out
    assert _backs_off(quick_backoff)


async def test_an_absent_bus_is_retried_with_backoff_and_not_called_a_squatter(
    tmp_data_dir, free_port, quick_backoff, monkeypatch, capsys,
):
    monkeypatch.setattr(spawn, "ensure_server_running", lambda *a, **k: False)
    listener = client_mod.Client(port=free_port, name="luffy", ppid=700102)

    still_running = await _retry_for_a_while(listener, quick_backoff)

    out = capsys.readouterr().out
    assert still_running
    assert out.count(f"nobody is listening on port {free_port}; retrying") == 1
    assert "held by something" not in out
    assert _backs_off(quick_backoff)


HANDSHAKE_SAID = ("[interagents] handshake with the bus on port {port} failed "
                  "(InvalidHandshake); retrying\n")


@pytest.mark.parametrize("where, error, said", [
    ("connect", websockets.InvalidHandshake("cut"), HANDSHAKE_SAID),
    ("connect", asyncio.TimeoutError(), ""),
    ("ensure", OSError("bind"), ""),
])
async def test_a_passing_failure_does_not_end_the_listener(
    tmp_data_dir, free_port, quick_backoff, monkeypatch, capsys, where, error, said,
):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    monkeypatch.setattr(spawn, "ensure_server_running", lambda *a, **k: True)
    if where == "connect":
        monkeypatch.setattr(client_mod.websockets, "connect", fail)
    else:
        monkeypatch.setattr(spawn, "ensure_server_running", fail)
    listener = client_mod.Client(port=free_port, name="luffy", ppid=700103)

    still_running = await _retry_for_a_while(listener, quick_backoff)

    out = capsys.readouterr().out
    assert still_running
    assert out == said.format(port=free_port)
