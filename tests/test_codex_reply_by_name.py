"""A reply reaches the agent that asked, even after the session that asked ended."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import websockets

from bin import shared, storage
from bin.server import Server
from tests.waiting import wait_until_async

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex/monitor.py"
spec = importlib.util.spec_from_file_location("codex_monitor_by_name", ADAPTER)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


@pytest.fixture
async def bus(tmp_data_dir, free_port, monkeypatch):
    # The server runs inside the test process, so it is not a `server.py` by pid.
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
    task = asyncio.create_task(srv.serve())
    await srv.wait_ready()
    yield SimpleNamespace(server=srv, port=free_port, token=token)
    srv.stop()
    await asyncio.wait([task], timeout=10)


async def _join(bus, name):
    ws = await websockets.connect(f"ws://127.0.0.1:{bus.port}/", max_size=shared.WS_FRAME_CAP)
    sid = str(uuid.uuid4())
    await ws.send(json.dumps({
        "op": "hello", "session_id": sid, "name": name, "label": "claude",
        "cwd": "/tmp", "pid": 1, "role": shared.Role.AGENT.value, "token": bus.token,
    }))
    assert (await _frame(ws, "welcome"))["session_id"] == sid
    return ws, sid


async def _frame(ws, op):
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        if frame.get("op") == op:
            return frame


async def test_a_reply_to_an_ended_session_arrives_when_the_name_reconnects(
        bus, tmp_path, monkeypatch):
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", str(os.getpid()))
    journal = monitor.Journal(tmp_path / "journal.sqlite3", str(tmp_path))
    journal.set("thread_id", "thread-test")
    rpc = SimpleNamespace(run_turn=AsyncMock(return_value="Listo"))
    args = SimpleNamespace(name="codex-test", port=bus.port, allow_peer=[], turn_timeout=60)
    bridge = monitor.Monitor(args, journal, rpc)
    listener = asyncio.create_task(bridge.listener.run())
    try:
        await wait_until_async(lambda: bridge.listener.ever_connected, "the monitor did not join")
        asker, asked_from = await _join(bus, "milk")
        await asker.send(json.dumps({"op": "send", "to": "codex-test", "text": "review it"}))
        request = await wait_until_async(lambda: bridge.db.execute(
            "select * from messages where text = 'review it'").fetchone(), "request not stored")
        await asker.close()
        await wait_until_async(
            lambda: asked_from not in bus.server._registry, "the bus did not drop the asker")

        await bridge.process(request)
        # Asserted before reconnecting: a refused reply would otherwise only show
        # as a message that never arrives.
        assert journal.job(request["id"])["status"] == "done", "the bus did not take the reply"
        again, new_session = await _join(bus, "milk")
        arrived = await _frame(again, "msg")
        await again.close()

        assert new_session != asked_from
        assert arrived["text"] == f"answer: [reply-to:{request['id']}] Listo"
    finally:
        bridge.listener.stop()
        await asyncio.wait([listener], timeout=10)
        bridge.db.close()
        journal.db.close()


async def test_the_bus_refusal_reaches_the_caller_by_its_code(bus, monkeypatch):
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", str(os.getpid()))
    listener = monitor.client.Client(
        name="codex-test", label="codex", port=bus.port, ppid=os.getpid())
    running = asyncio.create_task(listener.run())
    try:
        await wait_until_async(lambda: listener.ever_connected, "the listener did not join")
        request = SimpleNamespace(all=False, to="never-seen", text="hola",
                                  in_reply_to_message_id=None, error_code=None)

        code = await monitor.send._run(request)
    finally:
        listener.stop()
        await asyncio.wait([running], timeout=10)

    assert (code, request.error_code) == (1, "unknown_peer")
