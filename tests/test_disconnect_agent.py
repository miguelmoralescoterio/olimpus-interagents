"""Disconnecting another agent, over a private bus on a free port with its own
data directory. Nothing here reaches the live bus."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import subprocess
import sys
import uuid
from types import SimpleNamespace

import pytest
import websockets

from bin import client as client_mod
from bin import disconnect, interagents, send, shared, storage
from bin import list as list_mod
from bin import server as server_mod
from bin.server import Server

REQUESTER_KEY = 4242
SCRIPT = disconnect.__file__
CAPABLE = list(shared.LISTENER_CAPABILITIES)


@pytest.fixture
async def bus(tmp_data_dir, free_port, monkeypatch):
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", str(REQUESTER_KEY))
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
    task = asyncio.create_task(srv.serve())
    await srv.wait_ready()
    yield srv, free_port, token
    srv.stop()
    await asyncio.wait_for(task, timeout=5.0)


async def _agent(port, token, name, *, capabilities=CAPABLE):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/", max_size=shared.WS_FRAME_CAP)
    sid, nonce = str(uuid.uuid4()), uuid.uuid4().hex
    await ws.send(json.dumps({
        "op": "hello", "session_id": sid, "name": name, "label": "claude", "nonce": nonce,
        "cwd": "/tmp", "pid": 1, "role": shared.Role.AGENT.value, "token": token,
        "capabilities": capabilities,
    }))
    assert json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))["op"] == "welcome"
    return ws, sid, nonce


def _write_state(port, token, sid, nonce):
    shared.secure_dir(shared.clients_dir())
    shared.client_session_path(REQUESTER_KEY).write_text(json.dumps({
        "session_id": sid, "nonce": nonce, "token": token, "host": "127.0.0.1", "port": port,
        # No process: a regression that falls back to disconnecting this session
        # must fail an assertion, not signal whoever runs the suite.
        "listener_pid": 0,
    }))


async def _requester(port, token, name="milk"):
    """A connected session whose listener state the CLI will find."""
    ws, sid, nonce = await _agent(port, token, name)
    _write_state(port, token, sid, nonce)
    return ws, sid


async def _cli(*argv):
    return await asyncio.to_thread(disconnect.main, list(argv))


async def _next(ws, op):
    while True:
        try:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            raise AssertionError(f"no {op!r} frame arrived") from None
        if frame.get("op") == op:
            return frame


async def _closed(ws):
    try:
        await asyncio.wait_for(ws.wait_closed(), timeout=2.0)
    except asyncio.TimeoutError:
        raise AssertionError("the server did not close the connection") from None


def _names(srv):
    return sorted(c.name for c in srv._registry.values() if c.role == shared.Role.AGENT)


def _session(srv, session_id):
    row = dict(srv._store.connection.execute(
        "select * from sessions where id = ?", (session_id,),
    ).fetchone())
    # A missing column reads as absent, so the caller's comparison is what fails.
    return {key: row[key] for key in ("status", "disconnected_by") if key in row}


class TestDisconnectingAnAgent:
    async def test_only_the_named_agent_leaves_and_it_is_told_who_asked(self, bus, capsys):
        srv, port, token = bus
        milk, _ = await _requester(port, token)
        ghost, ghost_sid, _ = await _agent(port, token, "ghost")

        code = await _cli("--name", "ghost")
        notice = await _next(ghost, "disconnected")
        await _closed(ghost)

        assert code == 0
        assert notice == {"op": "disconnected", "by": "milk"}
        assert (ghost.close_code, ghost.close_reason) == (4002, "disconnected by request")
        assert _names(srv) == ["milk"]
        assert _session(srv, ghost_sid) == {"status": "disconnected", "disconnected_by": "milk"}
        assert capsys.readouterr().out == "disconnected 'ghost' (requested by 'milk')\n"
        await milk.close()

    async def test_the_others_are_told_that_it_left(self, bus):
        _, port, token = bus
        milk, _ = await _requester(port, token)
        _, ghost_sid, _ = await _agent(port, token, "ghost")

        await _cli("--name", "ghost")

        assert (await _next(milk, "peer_left"))["session_id"] == ghost_sid
        await milk.close()

    async def test_an_older_listener_is_dropped_but_the_command_warns_it_returns(
        self, bus, capsys,
    ):
        srv, port, token = bus
        milk, _ = await _requester(port, token)
        await _agent(port, token, "old", capabilities=[shared.CAP_ACK])

        code = await _cli("--name", "old")

        assert code == 0
        assert "will reconnect on its own" in capsys.readouterr().out
        assert _names(srv) == ["milk"]
        await milk.close()

    async def test_a_session_may_name_itself(self, bus):
        srv, port, token = bus
        milk, milk_sid = await _requester(port, token)

        code = await _cli("--name", "milk")

        assert code == 0
        assert _names(srv) == []
        assert _session(srv, milk_sid)["disconnected_by"] == "milk"
        await milk.close()

    @pytest.mark.parametrize("name", ["nobody", "gho"])
    async def test_a_name_nobody_holds_exactly_is_a_failure(self, bus, capsys, name):
        srv, port, token = bus
        milk, _ = await _requester(port, token)
        ghost, _, _ = await _agent(port, token, "ghost")

        code = await _cli("--name", name)
        captured = capsys.readouterr()

        assert code == 1
        assert captured.err == f"error: unknown_peer: no connected agent named {name!r}\n"
        assert captured.out == ""
        assert _names(srv) == ["ghost", "milk"]
        await milk.close()
        await ghost.close()

    async def test_the_trace_survives_a_reconnect_of_the_same_session(self, bus):
        srv, port, token = bus
        milk, _ = await _requester(port, token)
        _, ghost_sid, _ = await _agent(port, token, "ghost")
        await _cli("--name", "ghost")

        srv._store.upsert_session(
            session_id=ghost_sid, name="ghost", label="claude", cwd="/tmp", pid=1,
            connected_at="2026-12-02T12:00:00+00:00",
        )
        srv._store.mark_session_disconnected(
            session_id=ghost_sid, disconnected_at="2026-12-02T13:00:00+00:00",
        )

        assert _session(srv, ghost_sid) == {"status": "disconnected", "disconnected_by": "milk"}
        await milk.close()

    async def test_an_ordinary_departure_names_nobody(self, bus):
        srv, port, token = bus
        ws, sid, _ = await _agent(port, token, "ghost")
        await ws.close()
        for _ in range(100):
            if _session(srv, sid)["status"] == "disconnected":
                break
            await asyncio.sleep(0.02)

        assert _session(srv, sid) == {"status": "disconnected", "disconnected_by": None}


class TestTheRecordCannotBeWritten:
    @pytest.mark.parametrize("failure", ["no store", "write fails"])
    async def test_the_agent_still_leaves_and_the_command_says_it_was_not_recorded(
        self, bus, capsys, monkeypatch, failure,
    ):
        srv, port, token = bus
        milk, _ = await _requester(port, token)
        await _agent(port, token, "ghost")
        store = srv._store
        if failure == "no store":
            srv._store = None
        else:
            def refuse(**kwargs):
                raise sqlite3.OperationalError("database is locked")
            monkeypatch.setattr(store, "mark_session_disconnected", refuse)

        code = await _cli("--name", "ghost")
        srv._store = store

        assert code == 0
        assert "(not recorded in SQLite)" in capsys.readouterr().out
        assert _names(srv) == ["milk"]
        monkeypatch.undo()
        await milk.close()

    async def test_a_peer_that_cannot_take_the_notice_is_closed_anyway(
        self, bus, caplog, monkeypatch,
    ):
        srv, port, token = bus
        milk, _ = await _requester(port, token)
        ghost, _, _ = await _agent(port, token, "ghost")
        target = next(c for c in srv._registry.values() if c.name == "ghost")

        names_during_notice = []

        async def stuck(_frame):
            names_during_notice.append(_names(srv))
            await asyncio.Event().wait()

        monkeypatch.setattr(server_mod, "DISCONNECT_NOTICE_TIMEOUT_S", 0.05)
        monkeypatch.setattr(target.ws, "send", stuck)
        with caplog.at_level(logging.WARNING):
            code = await _cli("--name", "ghost")
        await _closed(ghost)

        assert code == 0
        assert ghost.close_code == 4002
        assert "disconnect notice to 'ghost' not sent: TimeoutError" in caplog.text
        assert names_during_notice == [["milk"]], "the name is free before the notice"
        await milk.close()


class TestTheOpItself:
    @pytest.mark.parametrize("name", [None, 7, "", "Not Valid"])
    async def test_the_server_rejects_a_malformed_name(self, bus, name):
        _, port, token = bus
        ws, _, _ = await _agent(port, token, "milk")

        await ws.send(json.dumps({"op": "disconnect_peer", "name": name}))

        assert (await _next(ws, "error"))["code"] == shared.ErrorCode.INVALID_NAME
        await ws.close()

    async def test_a_request_from_a_session_that_already_left_is_refused(self, bus):
        srv, port, token = bus
        milk, milk_sid, nonce = await _agent(port, token, "milk")
        ghost, _, _ = await _agent(port, token, "ghost")
        control = await websockets.connect(f"ws://127.0.0.1:{port}/")
        await control.send(json.dumps({
            "op": "hello", "role": "control", "for_session": milk_sid, "nonce": nonce,
            "token": token,
        }))
        await _next(control, "welcome")
        await milk.close()
        for _ in range(100):
            if milk_sid not in srv._registry:
                break
            await asyncio.sleep(0.02)

        await control.send(json.dumps({"op": "disconnect_peer", "name": "ghost"}))

        assert (await _next(control, "error"))["code"] == shared.ErrorCode.UNAUTHORIZED
        assert _names(srv) == ["ghost"]
        await control.close()
        await ghost.close()


class TestTheListenerStops:
    async def test_a_current_listener_does_not_come_back(self, bus, capsys, monkeypatch):
        srv, port, token = bus
        monkeypatch.setattr(client_mod.spawn, "ensure_server_running", lambda *a, **k: None)
        listener = client_mod.Client(port=port, name="ghost", ppid=999)
        running = asyncio.create_task(listener.run())
        for _ in range(100):
            if _names(srv) == ["ghost"]:
                break
            await asyncio.sleep(0.02)
        milk, _ = await _requester(port, token)

        await _cli("--name", "ghost")
        stopped_alone, _ = await asyncio.wait({running}, timeout=3.0)
        listener.stop()
        _, still_running = await asyncio.wait({running}, timeout=3.0)
        for task in still_running:
            task.cancel()

        assert stopped_alone, "the listener kept running after being disconnected"
        assert running.result() == 0
        assert "[interagents] disconnected by 'milk'; not reconnecting" in capsys.readouterr().out
        assert _names(srv) == ["milk"]
        await milk.close()


class TestArgumentsNeverDisconnectByAccident:
    @pytest.mark.parametrize("argv, exit_code", [
        (["--help"], 0), (["-h"], 0), (["--bogus"], 2), (["ghost"], 2),
        (["--nam", "ghost"], 2), (["--name"], 2),
    ])
    def test_help_and_unknown_arguments_signal_nothing(self, monkeypatch, argv, exit_code):
        calls = []
        monkeypatch.setattr(disconnect, "disconnect", lambda: calls.append("self"))
        monkeypatch.setattr(disconnect, "disconnect_agent", calls.append)

        with pytest.raises(SystemExit) as stop:
            disconnect.main(argv)

        assert stop.value.code == exit_code
        assert calls == []

    @pytest.mark.parametrize("argv", [["--help"], ["--bogus"]])
    def test_the_real_script_leaves_the_listener_running(self, tmp_data_dir, argv):
        listener = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", "interagents"],
        )
        try:
            shared.secure_dir(shared.clients_dir())
            path = shared.client_session_path(REQUESTER_KEY)
            path.write_text(json.dumps(
                {"session_id": "s", "nonce": "n", "listener_pid": listener.pid},
            ))
            env = dict(os.environ, INTERAGENTS_PPID_OVERRIDE=str(REQUESTER_KEY))

            subprocess.run([sys.executable, SCRIPT, *argv], env=env, capture_output=True,
                           timeout=20)

            with pytest.raises(subprocess.TimeoutExpired):
                listener.wait(timeout=0.5)
            assert path.exists()
        finally:
            listener.kill()
            listener.wait()

    def test_no_arguments_still_disconnects_this_session(self, monkeypatch):
        monkeypatch.setattr(disconnect, "disconnect", lambda: 7)

        assert disconnect.main([]) == 7

    @pytest.mark.parametrize("name", ["", "Not Valid"])
    def test_an_invalid_name_never_falls_back_to_this_session(self, monkeypatch, capsys, name):
        calls = []
        monkeypatch.setattr(disconnect, "disconnect", lambda: calls.append("self"))

        assert disconnect.main([f"--name={name}"]) == 2
        assert calls == []
        assert capsys.readouterr().err == f"invalid name: {name!r}\n"


class TestCommandFailures:
    def test_it_needs_a_connected_session(self, tmp_data_dir, monkeypatch, capsys):
        monkeypatch.setattr(disconnect.discover, "find_listener_state", lambda: None)

        assert disconnect.disconnect_agent("ghost") == 1
        assert "not connected" in capsys.readouterr().err

    def test_it_sends_no_token_to_an_unverified_server(self, monkeypatch, capsys):
        monkeypatch.setattr(disconnect.discover, "find_listener_state", lambda: {"port": 1})
        monkeypatch.setattr(disconnect.shared, "verify_server_identity", lambda h, p: False)
        sent = []
        monkeypatch.setattr(disconnect, "_request_disconnect", lambda *a: sent.append(a))

        assert disconnect.disconnect_agent("ghost") == 1
        assert sent == []
        assert "identity check failed" in capsys.readouterr().err

    async def test_a_stale_listener_state_is_reported(self, bus, capsys):
        _, port, token = bus
        _write_state(port, token, "gone", "n")

        assert await _cli("--name", "ghost") == 1
        assert capsys.readouterr().err.startswith("error: unknown_peer: no listener for 'gone'")

    async def test_an_unreachable_bus_is_not_reported_as_success(
        self, tmp_data_dir, free_port, monkeypatch, capsys,
    ):
        monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", str(REQUESTER_KEY))
        monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
        _write_state(free_port, "t", "s", "n")

        assert await _cli("--name", "ghost") == 1
        assert "disconnect of 'ghost' not confirmed" in capsys.readouterr().err

    def test_an_older_server_is_named_as_the_reason(self, capsys):
        code = disconnect._report("ghost", {
            "op": "error", "code": "unknown_op", "message": "unknown op 'disconnect_peer'",
        })

        assert code == 1
        assert "the running server predates disconnect --name" in capsys.readouterr().err


class TestGenericCli:
    @pytest.mark.parametrize("argv, forwarded", [
        (["disconnect"], []),
        (["disconnect", "--name", "ghost"], ["--name=ghost"]),
        (["disconnect", "--name", ""], ["--name="]),
    ])
    def test_the_name_reaches_the_disconnect_script(self, monkeypatch, argv, forwarded):
        runs = []
        monkeypatch.setattr(sys, "argv", ["interagents", *argv])
        monkeypatch.setattr(interagents, "_exec_script", lambda s, a: runs.append((s, a)) or 0)

        interagents.main()

        assert runs == [("disconnect.py", forwarded)]

    @pytest.mark.parametrize("argv", [["disconnect", "--help"], ["disconnect", "--nam", "x"]])
    def test_help_and_abbreviations_run_nothing(self, monkeypatch, argv):
        runs = []
        monkeypatch.setattr(sys, "argv", ["interagents", *argv])
        monkeypatch.setattr(interagents, "_exec_script", lambda s, a: runs.append(s))

        with pytest.raises(SystemExit):
            interagents.main()

        assert runs == []


class TestSchema:
    def test_an_existing_database_gains_the_column_without_a_version_bump(self, tmp_data_dir):
        path = tmp_data_dir / "interagents.sqlite3"
        old = storage.connect(path)
        old.execute("alter table sessions drop column disconnected_by")
        old.close()

        migrated = storage.connect(path)
        try:
            assert storage._has_disconnected_by(migrated)
            assert migrated.execute("pragma user_version").fetchone()[0] == storage.SCHEMA_VERSION
        finally:
            migrated.close()

    @pytest.mark.parametrize("checks, raises", [([False, True], False), ([False, False], True)])
    def test_losing_the_race_to_add_it_is_fine_but_a_real_failure_is_not(
        self, monkeypatch, checks, raises,
    ):
        answers = iter(checks)
        monkeypatch.setattr(storage, "_has_disconnected_by", lambda conn: next(answers))

        class Refusing:
            def execute(self, sql):
                raise sqlite3.OperationalError("duplicate column name")

        if raises:
            with pytest.raises(sqlite3.OperationalError):
                storage.ensure_disconnected_by(Refusing())
        else:
            assert storage.ensure_disconnected_by(Refusing()) is None

    def test_marking_an_unknown_session_reports_false(self, tmp_data_dir):
        store = storage.SqliteMessageStore.open(tmp_data_dir / "interagents.sqlite3")
        try:
            assert store.mark_session_disconnected(
                session_id="ghost", disconnected_at="2026-12-02T12:00:00+00:00",
                disconnected_by="milk",
            ) is False
        finally:
            store.close()


class TestConnectFailuresSayWhy:
    @staticmethod
    def _times_out(monkeypatch, module):
        async def connect(*args, **kwargs):
            raise asyncio.TimeoutError()

        monkeypatch.setattr(module.websockets, "connect", connect)
        monkeypatch.setattr(module.shared, "verify_server_identity", lambda host, port: True)
        monkeypatch.setattr(
            module.discover, "find_listener_state_with_path",
            lambda: ({"token": "t", "session_id": "s", "nonce": "n"}, None),
        )

    @pytest.mark.parametrize("module", [send, list_mod])
    async def test_a_connect_timeout_is_named(self, monkeypatch, capsys, module):
        self._times_out(monkeypatch, module)
        args = SimpleNamespace(**{"self": False, "all": False, "to": "x", "text": "t",
                                  "in_reply_to_message_id": None})

        assert await module._run(args) == 1
        assert capsys.readouterr().err == "connect failed: timed out\n"

    def test_a_disconnect_timeout_is_not_a_blank_reason(self, monkeypatch, capsys):
        async def times_out(*args):
            raise asyncio.TimeoutError()

        monkeypatch.setattr(disconnect.discover, "find_listener_state", lambda: {"port": 1})
        monkeypatch.setattr(disconnect.shared, "verify_server_identity", lambda h, p: True)
        monkeypatch.setattr(disconnect, "_request_disconnect", times_out)

        assert disconnect.disconnect_agent("ghost") == 1
        assert capsys.readouterr().err == (
            "disconnect of 'ghost' not confirmed: TimeoutError: no detail\n"
        )
