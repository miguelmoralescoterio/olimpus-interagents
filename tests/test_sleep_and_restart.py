"""The bus across a suspended machine and an abrupt death, with real processes:
a private server and listener on a free port, suspended with SIGSTOP and killed
with SIGKILL. Waits poll a condition with a deadline."""

from __future__ import annotations

import json
import os
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import websockets

from bin import bootstrap, shared, spawn, storage, watchdog

BIN = Path(__file__).resolve().parent.parent / "skills" / "interagents" / "bin"
DEADLINE_S = 40.0
pytestmark = pytest.mark.slow


def _until(condition, what: str):
    deadline = time.monotonic() + DEADLINE_S
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"never happened: {what}")


class Listener:
    """A real `client.py`, its stdout read as it comes."""

    def __init__(self, port: int, name: str) -> None:
        env = dict(os.environ, INTERAGENTS_PPID_OVERRIDE=str(port))
        self.process = subprocess.Popen(
            [sys.executable, str(BIN / "client.py"), "--port", str(port), "--name", name,
             "--idle-shutdown-minutes", "10"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, text=True,
        )
        self.lines: queue.Queue[str] = queue.Queue()
        self.seen: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            self.lines.put(line)

    def printed(self, text: str) -> bool:
        while not self.lines.empty():
            self.seen.append(self.lines.get())
        return any(text in line for line in self.seen)


def _server_pid(port: int) -> int | None:
    try:
        return int(shared.pidfile_path(port, "127.0.0.1").read_text())
    except (OSError, ValueError):
        return None


def _start_server(port: int) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, str(BIN / "server.py"), "--host", "127.0.0.1", "--port", str(port),
         "--idle-shutdown-minutes", "0"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _until(lambda: _server_pid(port) == process.pid
           and spawn.is_server_up("127.0.0.1", port), "server up")
    return process


@pytest.fixture
def bus(tmp_data_dir, free_port):
    """(port, processes to clean up). A server a client spawned is found by pidfile."""
    shared.secure_dir(tmp_data_dir)
    processes: list[subprocess.Popen] = []
    yield free_port, processes
    for process in reversed(processes):
        process.kill()
        process.wait(timeout=10)
    pid = _server_pid(free_port)
    if pid and pid not in {p.pid for p in processes} and shared.safe_pid_alive(pid):
        os.kill(pid, signal.SIGKILL)


def _rows(sql: str, *params):
    connection = sqlite3.connect(storage.db_path())
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _known(name: str):
    return lambda: storage.db_path().exists() and _rows(
        "select 1 from sqlite_master where name = 'agents'") and _rows(
        "select 1 from agents where name = ?", name)


async def _send(port: int, to: str, text: str) -> str:
    """Send as a second agent and return the message id the bus gave it."""
    token = shared.ensure_token(shared.token_path())
    async with websockets.connect(f"ws://127.0.0.1:{port}/") as ws:
        await ws.send(json.dumps({
            "op": "hello", "role": "agent", "name": "sender", "label": "test",
            "session_id": "sender-session", "token": token, "pid": os.getpid(), "cwd": "/",
        }))
        assert json.loads(await ws.recv())["op"] == "welcome"
        await ws.send(json.dumps({"op": "send", "to": to, "text": text}))
        while True:
            reply = json.loads(await ws.recv())
            if reply["op"] in ("sent", "queued", "error"):
                assert reply["op"] != "error", reply.get("code")
                return reply["msg_id"]


def _restarts():
    return [e.code for e in bootstrap.open_rescue_log().read().entries
            if e.kind == "server_started"]


def _healthy() -> str:
    return _rows("pragma quick_check")[0][0]


def test_a_suspended_machine_wakes_with_the_bus_serving(bus, monkeypatch):
    port, processes = bus
    monkeypatch.setattr(watchdog, "PROBE_TIMEOUT_S", 0.5)
    server = _start_server(port)
    processes.append(server)

    server.send_signal(signal.SIGSTOP)
    asleep = watchdog.probe("127.0.0.1", port)
    server.send_signal(signal.SIGCONT)
    awake = _until(lambda: watchdog.probe("127.0.0.1", port).up, "answers again")

    assert (asleep.up, awake) == (False, True)
    assert server.poll() is None
    assert _healthy() == "ok"


async def test_what_arrived_while_an_agent_slept_reaches_it_after_a_restart(bus):
    port, processes = bus
    server = _start_server(port)
    processes.append(server)
    napper = Listener(port, "napper")
    processes.append(napper.process)
    _until(_known("napper"), "napper registered")

    napper.process.send_signal(signal.SIGSTOP)
    server.kill()
    server.wait(timeout=10)
    processes.append(_start_server(port))
    msg_id = await _send(port, "napper", "while you slept")
    napper.process.send_signal(signal.SIGCONT)

    _until(lambda: napper.printed(f"msg={msg_id}"), "the sleeper got its message")
    assert _restarts() == ["first", "unclean"]
    assert _healthy() == "ok"


def test_a_killed_server_comes_back_by_itself_and_leaves_a_row(bus):
    port, processes = bus
    server = _start_server(port)
    processes.append(server)
    listener = Listener(port, "survivor")
    processes.append(listener.process)
    _until(_known("survivor"), "survivor registered")

    server.send_signal(signal.SIGKILL)
    server.wait(timeout=10)
    replacement = _until(
        lambda: (pid := _server_pid(port)) and pid != server.pid
        and spawn.is_server_up("127.0.0.1", port) and pid,
        "a new server nobody started by hand")
    _until(lambda: _restarts() == ["first", "unclean"], "the crash left its row")

    assert replacement != server.pid
    assert _healthy() == "ok"
