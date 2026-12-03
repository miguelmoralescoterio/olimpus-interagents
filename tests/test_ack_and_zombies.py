"""Client ack (D3) and zombie names, over a real bus.

`ack` means the listener process printed the message. It is never recorded as
`read`: whether the model processed it is a different fact.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

import pytest
import websockets

from bin import client as client_mod
from bin import shared
from bin.server import Server

SILENCE_S = 0.4
ACK = [shared.CAP_ACK]


@pytest.fixture
async def bus(tmp_data_dir, free_port, monkeypatch):
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    monkeypatch.setenv("INTERAGENTS_ZOMBIE_PROBE_SECONDS", "0.3")
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
    task = asyncio.create_task(srv.serve())
    await srv.wait_ready()
    yield srv, free_port, token
    srv.stop()
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except asyncio.TimeoutError:
        task.cancel()


async def _agent(port, token, name, label="claude", capabilities=None, sid=None):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/", max_size=shared.WS_FRAME_CAP)
    sid = sid or str(uuid.uuid4())
    hello = {
        "op": "hello", "session_id": sid, "name": name, "label": label, "nonce": uuid.uuid4().hex,
        "cwd": "/tmp", "pid": 1, "role": shared.Role.AGENT.value, "token": token,
    }
    if capabilities is not None:
        hello["capabilities"] = capabilities
    await ws.send(json.dumps(hello))
    welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
    return ws, sid, welcome


async def _next(ws, *ops, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if frame.get("op") in (*ops, "error"):
            return frame


async def _quiet(ws, *ops):
    try:
        await _next(ws, *ops, timeout=SILENCE_S)
    except asyncio.TimeoutError:
        return True
    return False


async def _settle(predicate, *, limit=3.0):
    deadline = asyncio.get_running_loop().time() + limit
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


def _delivery(srv, message_id, session_id):
    row = srv._store.connection.execute(
        "select delivery_state from message_deliveries where message_id = ? and session_id = ?",
        (message_id, session_id),
    ).fetchone()
    return row["delivery_state"] if row else None


def _inbox(srv, message_id):
    row = srv._store.connection.execute(
        "select delivered_at, acked_at from inbox where message_id = ?", (message_id,),
    ).fetchone()
    return None if row is None else (row["delivered_at"] is not None, row["acked_at"] is not None)


class TestAckNegotiation:
    async def test_a_listener_that_offers_ack_gets_it_in_the_welcome(self, bus):
        _, port, token = bus
        ws, _, welcome = await _agent(port, token, "luffy", capabilities=ACK)
        await ws.close()

        assert welcome["capabilities"] == list(shared.SERVER_CAPABILITIES)

    async def test_an_ack_without_negotiating_it_is_refused(self, bus):
        _, port, token = bus
        ws, _, _ = await _agent(port, token, "luffy")
        try:
            await ws.send(json.dumps({"op": "ack", "msg_id": "m1"}))
            frame = await _next(ws, "ack")
        finally:
            await ws.close()

        assert (frame["op"], frame["code"]) == ("error", shared.ErrorCode.UNKNOWN_OP)

    @pytest.mark.parametrize("msg_id", [None, "", 7, ["m1"]])
    async def test_an_ack_needs_a_message_id(self, bus, msg_id):
        _, port, token = bus
        ws, _, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            await ws.send(json.dumps({"op": "ack", "msg_id": msg_id}))
            frame = await _next(ws, "ack")
        finally:
            await ws.close()

        assert (frame["op"], frame["code"]) == ("error", shared.ErrorCode.INVALID_PAYLOAD)

    async def test_an_ack_for_a_message_that_does_not_exist_is_silent(self, bus):
        srv, port, token = bus
        ws, sid, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            await ws.send(json.dumps({"op": "ack", "msg_id": "ghost"}))
            silent = await _quiet(ws, "error")
        finally:
            await ws.close()

        assert silent is True
        assert _delivery(srv, "ghost", sid) is None


class TestAckMarksDeliveredNotRead:
    async def test_push_alone_leaves_an_ack_listener_pending_until_it_acks(self, bus):
        srv, port, token = bus
        sender, _, _ = await _agent(port, token, "milk")
        target, sid, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "ping"}))
            msg = await _next(target, "msg")
            pushed_state = _delivery(srv, msg["msg_id"], sid)
            pushed_inbox = _inbox(srv, msg["msg_id"])
            await target.send(json.dumps({"op": "ack", "msg_id": msg["msg_id"]}))
            acked = await _settle(lambda: _delivery(srv, msg["msg_id"], sid) == "delivered")
        finally:
            await sender.close()
            await target.close()

        assert (pushed_state, pushed_inbox) == ("pending", (False, False))
        assert acked is True
        assert _inbox(srv, msg["msg_id"]) == (True, True)

    @pytest.mark.parametrize("label", ["claude", "codex"])
    async def test_a_claude_ack_is_delivered_not_read(self, bus, label):
        srv, port, token = bus
        sender, _, _ = await _agent(port, token, "milk")
        target, sid, _ = await _agent(port, token, "luffy", label=label, capabilities=ACK)
        try:
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "ping"}))
            msg = await _next(target, "msg")
            await target.send(json.dumps({"op": "ack", "msg_id": msg["msg_id"]}))
            await _settle(lambda: _delivery(srv, msg["msg_id"], sid) != "pending")
        finally:
            await sender.close()
            await target.close()

        assert _delivery(srv, msg["msg_id"], sid) == "delivered"

    async def test_a_listener_without_ack_keeps_the_legacy_marking(self, bus):
        srv, port, token = bus
        sender, _, _ = await _agent(port, token, "milk")
        target, sid, _ = await _agent(port, token, "luffy", label="claude")
        try:
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "ping"}))
            msg = await _next(target, "msg")
        finally:
            await sender.close()
            await target.close()

        assert _delivery(srv, msg["msg_id"], sid) == "read"
        assert _inbox(srv, msg["msg_id"]) == (True, False)

    async def test_the_sender_is_still_told_delivered_when_the_push_succeeded(self, bus):
        _, port, token = bus
        sender, _, _ = await _agent(port, token, "milk", capabilities=[shared.CAP_ACCEPTED])
        target, _, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "ping"}))
            accepted = await _next(sender, "accepted")
        finally:
            await sender.close()
            await target.close()

        assert (accepted["state"], accepted["persisted"]) == ("delivered", True)

    async def test_a_failed_ack_write_is_logged_and_leaves_the_message_pending(
        self, bus, caplog,
    ):
        srv, port, token = bus
        sender, _, _ = await _agent(port, token, "milk")
        target, sid, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "ping"}))
            msg = await _next(target, "msg")

            def broken(**_kwargs):
                raise RuntimeError("disk full")

            srv._store.ack_delivery = broken
            with caplog.at_level(logging.WARNING, logger="interagents.server"):
                await target.send(json.dumps({"op": "ack", "msg_id": msg["msg_id"]}))
                logged = await _settle(
                    lambda: "ack persistence failed: disk full" in caplog.text,
                )
        finally:
            await sender.close()
            await target.close()

        assert logged is True
        assert _delivery(srv, msg["msg_id"], sid) == "pending"

    async def test_an_ack_with_no_store_is_ignored(self, bus):
        srv, port, token = bus
        target, _, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            real, srv._store = srv._store, None
            await target.send(json.dumps({"op": "ack", "msg_id": "m1"}))
            silent = await _quiet(target, "error")
            srv._store = real
        finally:
            await target.close()

        assert silent is True


class TestUnackedMessagesComeBack:
    async def test_a_push_never_acked_is_pushed_again_until_it_is(self, bus):
        srv, port, token = bus
        sender, _, _ = await _agent(port, token, "milk")
        first, first_sid, _ = await _agent(port, token, "luffy", capabilities=ACK)
        await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "ping"}))
        msg = await _next(first, "msg")
        await first.close()
        await _settle(lambda: "luffy" not in {c.name for c in srv._registry.values()})

        second, second_sid, _ = await _agent(port, token, "luffy", capabilities=ACK)
        again = await _next(second, "msg")
        await second.send(json.dumps({"op": "ack", "msg_id": again["msg_id"]}))
        await _settle(lambda: _delivery(srv, msg["msg_id"], second_sid) == "delivered")
        await second.close()
        await _settle(lambda: "luffy" not in {c.name for c in srv._registry.values()})

        third, _, _ = await _agent(port, token, "luffy", capabilities=ACK)
        try:
            repushed = not await _quiet(third, "msg")
        finally:
            await sender.close()
            await third.close()

        assert again["msg_id"] == msg["msg_id"]
        assert again["queued"] is True
        assert repushed is False
        assert _delivery(srv, msg["msg_id"], first_sid) == "pending"


class _GhostSocket:
    """A registry entry whose connection answers nothing, or fails as told."""

    def __init__(self, ping_outcome="hang", close_fails=False):
        self.ping_outcome = ping_outcome
        self.close_fails = close_fails
        self.closed_with = None
        self.sent = []

    async def ping(self):
        if self.ping_outcome == "closed":
            raise websockets.ConnectionClosedError(None, None)
        if self.ping_outcome == "broken":
            raise RuntimeError("probe exploded")
        return asyncio.get_running_loop().create_future()

    async def send(self, payload):
        self.sent.append(payload)

    async def close(self, code=1000, reason=""):
        self.closed_with = (code, reason)
        if self.close_fails:
            raise ConnectionResetError("already gone")


def _plant_ghost(srv, name, ghost, sid="ghost-sid"):
    srv._registry[sid] = ghost_state = _ghost_state(ghost, name, sid)
    return ghost_state


def _ghost_state(ghost, name, sid):
    from bin.server import ClientState

    return ClientState(
        session_id=sid, role=shared.Role.AGENT, name=name, label="claude", cwd="/tmp",
        pid=4242, nonce="n", ws=ghost,
    )


class TestZombieNames:
    @pytest.mark.parametrize("outcome", ["hang", "closed"])
    async def test_a_holder_that_does_not_answer_loses_the_name(self, bus, caplog, outcome):
        srv, port, token = bus
        ghost = _GhostSocket(outcome)
        _plant_ghost(srv, "kanon", ghost)
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            ws, sid, welcome = await _agent(port, token, "kanon")
        await ws.close()

        assert (welcome["op"], welcome["assigned_name"]) == ("welcome", "kanon")
        assert "ghost-sid" not in srv._registry
        assert ghost.closed_with == (4001, "name reclaimed")
        assert "evicted zombie holder of name 'kanon' (session ghost-sid, pid 4242)" in caplog.text

    async def test_a_holder_whose_close_fails_is_still_evicted(self, bus):
        srv, port, token = bus
        ghost = _GhostSocket("closed", close_fails=True)
        _plant_ghost(srv, "kanon", ghost)
        ws, _, welcome = await _agent(port, token, "kanon")
        await ws.close()

        assert (welcome["op"], welcome["assigned_name"]) == ("welcome", "kanon")
        assert ghost.closed_with == (4001, "name reclaimed")

    async def test_eviction_is_announced_and_persisted_as_a_disconnect(self, bus):
        srv, port, token = bus
        observer, _, _ = await _agent(port, token, "milk")
        _plant_ghost(srv, "kanon", _GhostSocket())
        srv._store.upsert_session(
            session_id="ghost-sid", name="kanon", label="claude", cwd="/tmp", pid=4242,
            connected_at="2026-11-02T10:00:00+00:00",
        )
        ws, _, _ = await _agent(port, token, "kanon")
        try:
            left = await _next(observer, "peer_left")
        finally:
            await ws.close()
            await observer.close()
        row = srv._store.connection.execute(
            "select disconnected_at from sessions where id = 'ghost-sid'"
        ).fetchone()

        assert left == {"op": "peer_left", "session_id": "ghost-sid"}
        assert row["disconnected_at"] is not None

    async def test_a_holder_that_answers_the_ping_keeps_the_name(self, bus):
        _, port, token = bus
        alive, _, _ = await _agent(port, token, "kanon")
        try:
            ws, _, reply = await _agent(port, token, "kanon")
        finally:
            await alive.close()
            await ws.close()

        assert (reply["op"], reply["code"]) == ("error", shared.ErrorCode.NAME_TAKEN)
        assert reply["candidates"] == ["kanon-2", "kanon-3", "kanon-4"]

    async def test_with_the_probe_off_a_silent_holder_keeps_the_name(self, bus, monkeypatch):
        srv, port, token = bus
        srv._zombie_probe_seconds = 0
        _plant_ghost(srv, "kanon", _GhostSocket())
        ws, _, reply = await _agent(port, token, "kanon")
        await ws.close()

        assert (reply["op"], reply["code"]) == ("error", shared.ErrorCode.NAME_TAKEN)
        assert "ghost-sid" in srv._registry

    async def test_an_inconclusive_probe_leaves_the_holder_alone_and_says_so(self, bus, caplog):
        srv, port, token = bus
        _plant_ghost(srv, "kanon", _GhostSocket("broken"))
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            ws, _, reply = await _agent(port, token, "kanon")
        await ws.close()

        assert (reply["op"], reply["code"]) == ("error", shared.ErrorCode.NAME_TAKEN)
        assert "zombie probe for 'kanon' inconclusive: probe exploded" in caplog.text
        assert "ghost-sid" in srv._registry

    async def test_a_nameless_hello_probes_nobody(self, bus):
        srv, port, token = bus
        ghost = _GhostSocket()
        _plant_ghost(srv, "", ghost)
        ws, _, welcome = await _agent(port, token, "")
        await ws.close()

        assert welcome["op"] == "welcome"
        assert "ghost-sid" in srv._registry

    async def test_the_new_hello_never_evicts_its_own_session(self, bus):
        srv, _, _ = bus
        ghost = _GhostSocket("closed")
        _plant_ghost(srv, "kanon", ghost, sid="same-sid")

        await srv._evict_zombie_holder("kanon", "same-sid")

        assert "same-sid" in srv._registry
        assert ghost.closed_with is None

    async def test_a_holder_replaced_during_the_probe_is_not_evicted(self, bus):
        srv, _, _ = bus
        original = _plant_ghost(srv, "kanon", _GhostSocket())
        replacement = _ghost_state(_GhostSocket(), "kanon", "ghost-sid")

        async def swap_during_probe(_holder):
            srv._registry["ghost-sid"] = replacement
            return True

        srv._is_zombie = swap_during_probe
        await srv._evict_zombie_holder("kanon", "new-sid")

        assert srv._registry["ghost-sid"] is replacement
        assert original.ws.closed_with is None
        assert replacement.ws.closed_with is None


def _delivery_states(srv):
    return [
        row["delivery_state"]
        for row in srv._store.connection.execute("select delivery_state from message_deliveries")
    ]


class TestListenerAcks:
    def _run(self, tmp_data_dir, free_port, monkeypatch, drive, *, callback=None):
        monkeypatch.setattr(client_mod.shared, "verify_server_identity", lambda host, port: True)
        monkeypatch.setattr(client_mod.spawn, "ensure_server_running", lambda *a, **kw: True)
        ctx = {"run_error": None}
        printed = []

        def record_print(line):
            srv = ctx.get("srv")
            printed.append((line, _delivery_states(srv) if srv else None))

        monkeypatch.setattr(client_mod, "_print_line", record_print)

        async def _scenario():
            shared.secure_dir(tmp_data_dir)
            token = shared.ensure_token(shared.token_path())
            srv = ctx["srv"] = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
            serve = asyncio.create_task(srv.serve())
            await srv.wait_ready()
            listener = client_mod.Client(
                host="127.0.0.1", port=free_port, name="luffy", ppid=990100 + free_port % 1000,
                on_message=callback, idle_shutdown_minutes=1,
            )
            run = asyncio.ensure_future(listener.run())
            try:
                await _settle(lambda: any(c.name == "luffy" for c in srv._registry.values()))
                sender, _, _ = await _agent(free_port, token, "milk")
                await drive(srv, sender, listener)
                await sender.close()
            finally:
                listener.stop()
                try:
                    await asyncio.wait_for(run, timeout=3.0)
                except asyncio.TimeoutError:
                    run.cancel()
                except RuntimeError as e:
                    ctx["run_error"] = str(e)
                srv.stop()
                await asyncio.wait_for(serve, timeout=3.0)

        asyncio.new_event_loop().run_until_complete(_scenario())
        self.run_error = ctx["run_error"]
        return printed

    def test_the_listener_acks_only_after_it_printed_the_message(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        final = []

        async def drive(srv, sender, listener):
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "hello there"}))
            await _settle(lambda: _delivery_states(srv) == ["delivered"])
            final.extend(_delivery_states(srv))

        printed = self._run(tmp_data_dir, free_port, monkeypatch, drive)

        shown = [(line, state) for line, state in printed if "hello there" in line]
        assert len(shown) == 1
        line, state_when_printed = shown[0]
        assert line.endswith(' from="milk" "claude"] hello there')
        assert state_when_printed == ["pending"]
        assert final == ["delivered"]

    def test_a_consumer_callback_counts_as_shown_before_the_ack(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        seen = []
        final = []

        async def consumer(payload):
            await asyncio.sleep(SILENCE_S)
            seen.append((payload["text"], _delivery_states(ctx_srv[0])))

        ctx_srv = []

        async def drive(srv, sender, listener):
            ctx_srv.append(srv)
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "via callback"}))
            await _settle(lambda: _delivery_states(srv) == ["delivered"])
            final.extend(_delivery_states(srv))

        printed = self._run(
            tmp_data_dir, free_port, monkeypatch, drive, callback=consumer,
        )

        assert seen == [("via callback", ["pending"])]
        assert final == ["delivered"]
        assert not any("via callback" in line for line, _ in printed)

    def test_a_consumer_that_fails_leaves_the_message_unacked(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        states = []

        async def broken(_payload):
            raise RuntimeError("consumer down")

        async def drive(srv, sender, listener):
            await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "never shown"}))
            await asyncio.sleep(SILENCE_S)
            states.extend(_delivery_states(srv))

        self._run(tmp_data_dir, free_port, monkeypatch, drive, callback=broken)

        assert states == ["pending"]
        assert self.run_error == "consumer down"


class TestListenerShowsEachMessageOnce:
    async def test_a_repush_of_a_shown_message_is_not_shown_twice_but_is_acked(self):
        shown = []

        async def consumer(payload):
            shown.append(payload["msg_id"])

        listener = client_mod.Client(name="luffy", ppid=990001, on_message=consumer)

        await listener._show({"msg_id": "m1", "text": "a"})
        await listener._show({"msg_id": "m1", "text": "a"})
        await listener._show({"msg_id": "m2", "text": "b"})

        assert shown == ["m1", "m2"]

    async def test_messages_without_an_id_are_always_shown(self):
        shown = []

        async def consumer(payload):
            shown.append(payload["text"])

        listener = client_mod.Client(name="luffy", ppid=990002, on_message=consumer)

        await listener._show({"text": "a"})
        await listener._show({"text": "b"})

        assert shown == ["a", "b"]

    async def test_the_memory_of_shown_ids_is_bounded_oldest_first(self, monkeypatch):
        monkeypatch.setattr(client_mod, "SHOWN_IDS_CAP", 2)
        shown = []

        async def consumer(payload):
            shown.append(payload["msg_id"])

        listener = client_mod.Client(name="luffy", ppid=990003, on_message=consumer)

        for msg_id in ("m1", "m2", "m3", "m3", "m2", "m1"):
            await listener._show({"msg_id": msg_id})

        assert shown == ["m1", "m2", "m3", "m1"]

    async def test_a_truncated_message_prints_its_pointer_once(self, monkeypatch):
        printed = []
        monkeypatch.setattr(client_mod, "_print_line", printed.append)
        listener = client_mod.Client(name="luffy", ppid=990004)
        long_text = "x" * (shared.STDOUT_CAP + 50)

        await listener._show({"msg_id": "m1", "from_name": "milk", "text": long_text})
        await listener._show({"msg_id": "m1", "from_name": "milk", "text": long_text})

        assert len(printed) == 2
        assert printed[0].startswith('[interagents msg=m1 from="milk" truncated=')
        assert printed[1] == client_mod._format_truncation_pointer("m1", len(long_text))

    async def test_ack_is_not_sent_without_a_message_id(self):
        sent = []

        class Wire:
            async def send(self, frame):
                sent.append(json.loads(frame))

        await client_mod.Client._ack(Wire(), None)
        await client_mod.Client._ack(Wire(), "")
        await client_mod.Client._ack(Wire(), "m1")

        assert sent == [{"op": "ack", "msg_id": "m1"}]


class _PushServer:
    """A bus that pushes the same message twice and records what the listener says."""

    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.frames = []
        self._server = None

    async def start(self, port):
        self._server = await websockets.serve(self._handle, "127.0.0.1", port)

    async def stop(self):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, ws):
        hello = json.loads(await ws.recv())
        self.frames.append(hello)
        await ws.send(json.dumps({
            "op": "welcome", "session_id": hello["session_id"],
            "assigned_name": hello["name"], "capabilities": self.capabilities,
        }))
        for _ in range(2):
            await ws.send(json.dumps({
                "op": "msg", "msg_id": "m1", "from": "milk-1", "from_name": "milk",
                "from_label": "claude", "text": "ping",
            }))
        try:
            async for raw in ws:
                self.frames.append(json.loads(raw))
        except websockets.ConnectionClosed:
            pass


class TestListenerAgainstAnyServer:
    def _listen(self, tmp_data_dir, free_port, monkeypatch, capabilities):
        monkeypatch.setattr(client_mod.shared, "verify_server_identity", lambda host, port: True)
        monkeypatch.setattr(client_mod.spawn, "ensure_server_running", lambda *a, **kw: True)
        shown = []

        async def consumer(payload):
            shown.append(payload["msg_id"])

        bus = _PushServer(capabilities)

        async def scenario():
            await bus.start(free_port)
            listener = client_mod.Client(
                host="127.0.0.1", port=free_port, name="luffy", ppid=990900 + free_port % 1000,
                on_message=consumer, idle_shutdown_minutes=1,
            )
            run = asyncio.ensure_future(listener.run())
            await _settle(lambda: len(bus.frames) >= 3 or shown == ["m1"] and len(bus.frames) >= 1)
            await asyncio.sleep(SILENCE_S)
            listener.stop()
            try:
                await asyncio.wait_for(run, timeout=3.0)
            except asyncio.TimeoutError:
                run.cancel()
            await bus.stop()

        asyncio.new_event_loop().run_until_complete(scenario())
        return shown, bus.frames

    def test_a_listener_offers_ack_and_acks_every_push_but_shows_it_once(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        shown, frames = self._listen(tmp_data_dir, free_port, monkeypatch, [shared.CAP_ACK])

        assert frames[0]["capabilities"] == list(shared.LISTENER_CAPABILITIES)
        assert shown == ["m1"]
        assert [f for f in frames if f["op"] == "ack"] == [
            {"op": "ack", "msg_id": "m1"}, {"op": "ack", "msg_id": "m1"},
        ]

    def test_a_listener_never_acks_a_server_that_did_not_negotiate_it(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        shown, frames = self._listen(tmp_data_dir, free_port, monkeypatch, [])

        assert shown == ["m1"]
        assert [f for f in frames if f["op"] == "ack"] == []
