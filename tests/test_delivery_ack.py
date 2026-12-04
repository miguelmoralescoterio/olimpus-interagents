"""Delivery acknowledgements, honest `queued`, exact names and CLI timeouts."""

from __future__ import annotations

import asyncio
import json
import uuid
from argparse import Namespace
from types import SimpleNamespace

import pytest
import websockets

from bin import list as list_cli
from bin import send, shared, storage
from bin.server import Server
from tests.waiting import wait_until_async

SILENCE_S = 0.4
ACCEPTED = [shared.CAP_ACCEPTED]
LIST_ARGS = Namespace()
setattr(LIST_ARGS, "self", False)  # `self` cannot be passed to Namespace(...)


@pytest.fixture
async def bus(tmp_data_dir, free_port):
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
    task = asyncio.create_task(srv.serve())
    await srv.wait_ready()
    yield srv, free_port, token
    srv.stop()
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except asyncio.TimeoutError:
        task.cancel()


async def _agent(port, token, name, label="claude", **extra):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/", max_size=shared.WS_FRAME_CAP)
    sid = str(uuid.uuid4())
    nonce = uuid.uuid4().hex
    await ws.send(json.dumps({
        "op": "hello", "session_id": sid, "name": name, "label": label, "nonce": nonce,
        "cwd": "/tmp", "pid": 1, "role": shared.Role.AGENT.value, "token": token, **extra,
    }))
    welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
    assert welcome["op"] == "welcome", welcome
    return ws, sid, nonce, welcome


async def _next(ws, *ops, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if frame.get("op") in (*ops, "error"):
            return frame


async def _silence(ws, *ops):
    try:
        await _next(ws, *ops, timeout=SILENCE_S)
    except asyncio.TimeoutError:
        return True
    return False


async def _direct(ws, to, text="hi"):
    await ws.send(json.dumps({"op": "send", "to": to, "text": text}))


class TestCapabilityNegotiation:
    async def test_welcome_advertises_the_server_capabilities(self, bus):
        _, port, token = bus
        ws, _, _, welcome = await _agent(port, token, "milk")
        await ws.close()

        assert welcome["capabilities"] == list(shared.SERVER_CAPABILITIES)

    @pytest.mark.parametrize("offered", [None, "accepted", ["unknown"], [1], {"accepted": True}])
    async def test_unusable_offers_leave_the_sender_on_the_legacy_contract(self, bus, offered):
        _, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk", capabilities=offered)
        target, _, _, _ = await _agent(port, token, "luffy")
        try:
            await _direct(sender, "luffy")
            await _next(target, "msg")
            legacy_silence = await _silence(sender, "accepted")
        finally:
            await sender.close()
            await target.close()

        assert legacy_silence, "A sender that did not opt in must not receive new frames"


class TestAcceptedAcknowledgement:
    async def test_live_direct_is_acknowledged_as_delivered_and_stored(self, bus):
        _, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk", capabilities=ACCEPTED)
        target, _, _, _ = await _agent(port, token, "luffy")
        try:
            await _direct(sender, "luffy", "review")
            msg = await _next(target, "msg")
            ack = await _next(sender, "accepted")
        finally:
            await sender.close()
            await target.close()

        assert ack == {
            "op": "accepted", "msg_id": msg["msg_id"], "to": "luffy",
            "state": "delivered", "persisted": True,
        }

    async def test_unreachable_but_stored_direct_is_acknowledged_as_pending(
        self, bus, monkeypatch,
    ):
        srv, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk", capabilities=ACCEPTED)
        target, _, _, _ = await _agent(port, token, "luffy")

        async def push_fails(_target, _msg):
            return False

        monkeypatch.setattr(srv, "_safe_send", push_fails)
        try:
            await _direct(sender, "luffy")
            ack = await _next(sender, "accepted")
        finally:
            await sender.close()
            await target.close()

        assert (ack["state"], ack["persisted"]) == ("pending", True)

    async def test_direct_neither_pushed_nor_stored_is_an_error_even_for_legacy_senders(
        self, bus, monkeypatch,
    ):
        srv, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        target, _, _, _ = await _agent(port, token, "luffy")

        async def push_fails(_target, _msg):
            return False

        monkeypatch.setattr(srv, "_safe_send", push_fails)
        monkeypatch.setattr(srv, "_persist_message", lambda msg, kind, recipients: False)
        try:
            await _direct(sender, "luffy")
            err = await _next(sender, "accepted")
        finally:
            await sender.close()
            await target.close()

        assert (err["op"], err["code"]) == ("error", shared.ErrorCode.DELIVERY_FAILED)

    async def test_live_direct_without_sqlite_reports_it_was_not_stored(self, bus):
        srv, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk", capabilities=ACCEPTED)
        target, _, _, _ = await _agent(port, token, "luffy")
        srv._store.close()
        srv._store = None
        try:
            await _direct(sender, "luffy")
            ack = await _next(sender, "accepted")
        finally:
            await sender.close()
            await target.close()

        assert (ack["state"], ack["persisted"]) == ("delivered", False)

    async def test_broadcast_is_acknowledged_with_recipients_and_reach(self, bus):
        _, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk", capabilities=ACCEPTED)
        first, _, _, _ = await _agent(port, token, "luffy")
        second, _, _, _ = await _agent(port, token, "kanon")
        try:
            await sender.send(json.dumps({"op": "broadcast", "text": "online"}))
            ack = await _next(sender, "accepted")
        finally:
            for ws in (sender, first, second):
                await ws.close()

        assert (ack["state"], ack["recipients"], ack["reached"], ack["persisted"]) == (
            "broadcast", 2, 2, True,
        )

    async def test_legacy_broadcast_sender_receives_no_acknowledgement(self, bus):
        _, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        peer, _, _, _ = await _agent(port, token, "luffy")
        try:
            await sender.send(json.dumps({"op": "broadcast", "text": "online"}))
            quiet = await _silence(sender, "accepted")
        finally:
            await sender.close()
            await peer.close()

        assert quiet


async def _gone(srv, sid):
    """The bus has noticed the close: the session left the registry."""
    await wait_until_async(lambda: sid not in srv._registry, "the bus did not drop the session")


class TestQueuedIsHonest:
    async def _offline_luffy(self, srv, port, token):
        luffy, sid, _, _ = await _agent(port, token, "luffy")
        await luffy.close()
        await _gone(srv, sid)

    async def test_queued_is_refused_when_the_message_could_not_be_stored(self, bus, monkeypatch):
        srv, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        await self._offline_luffy(srv, port, token)
        monkeypatch.setattr(srv, "_persist_message", lambda msg, kind, recipients: False)
        try:
            await _direct(sender, "luffy")
            reply = await _next(sender, "queued")
        finally:
            await sender.close()

        assert (reply["op"], reply["code"]) == ("error", shared.ErrorCode.PERSIST_FAILED)

    async def test_queued_is_only_promised_after_the_row_exists(self, bus):
        srv, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        await self._offline_luffy(srv, port, token)
        try:
            await _direct(sender, "luffy", "later")
            reply = await _next(sender, "queued")
        finally:
            await sender.close()

        stored = srv._store.connection.execute(
            "select kind, text from messages where id = ?", (reply["msg_id"],)
        ).fetchone()
        assert (reply["op"], stored["kind"], stored["text"]) == (
            "queued", storage.QUEUED_KIND, "later",
        )


class TestExactNameBeatsPrefix:
    async def test_offline_exact_name_is_queued_instead_of_reaching_a_prefix_match(self, bus):
        srv, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        kanon, kanon_sid, _, _ = await _agent(port, token, "kanon")
        await kanon.close()
        await _gone(srv, kanon_sid)
        other, _, _, _ = await _agent(port, token, "kanon-2")
        try:
            await _direct(sender, "kanon", "for the original")
            reply = await _next(sender, "queued")
            stray = await _silence(other, "msg")
            rearmed, _, _, _ = await _agent(port, token, "kanon")
            replay = await _next(rearmed, "msg")
            await rearmed.close()
        finally:
            await sender.close()
            await other.close()

        assert (reply["op"], reply["to"]) == ("queued", "kanon")
        assert stray, "The prefix match must not receive a message addressed to another name"
        assert (replay["text"], replay.get("queued")) == ("for the original", True)

    async def test_prefix_still_resolves_when_no_exact_name_exists(self, bus):
        _, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        target, _, _, _ = await _agent(port, token, "kanon-2")
        try:
            await _direct(sender, "kan", "by prefix")
            msg = await _next(target, "msg")
        finally:
            await sender.close()
            await target.close()

        assert msg["text"] == "by prefix"

    async def test_session_id_still_addresses_a_session(self, bus):
        _, port, token = bus
        sender, _, _, _ = await _agent(port, token, "milk")
        target, target_sid, _, _ = await _agent(port, token, "kanon")
        try:
            await _direct(sender, target_sid, "by id")
            msg = await _next(target, "msg")
        finally:
            await sender.close()
            await target.close()

        assert msg["text"] == "by id"


class TestPersistResult:
    async def test_a_failed_reply_bookkeeping_does_not_fail_the_stored_message(
        self, bus, monkeypatch,
    ):
        srv, _, _ = bus

        def boom(*_args, **_kwargs):
            raise RuntimeError("disposition table locked")

        monkeypatch.setattr(storage, "apply_reply_disposition", boom)
        msg = {
            "msg_id": "m1", "from": "s1", "from_name": "milk", "text": "answer: ok",
            "ts": "2026-12-01T10:00:00+00:00", "in_reply_to_message_id": "orig",
        }

        stored = srv._persist_message(msg, kind="direct", recipients=["s2"])

        assert stored is True

    async def test_a_storage_failure_is_reported_as_not_persisted(self, bus, monkeypatch):
        srv, _, _ = bus

        def boom(*_args, **_kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(storage, "store_message", boom)
        msg = {"msg_id": "m1", "from": "s1", "from_name": "milk", "text": "hi",
               "ts": "2026-12-01T10:00:00+00:00"}

        assert srv._persist_message(msg, kind="direct", recipients=["s2"]) is False


class TestSendOutcomeText:
    @pytest.mark.parametrize(("frame", "expected"), [
        ({"op": "accepted", "msg_id": "ab", "to": "luffy", "state": "delivered",
          "persisted": True},
         (0, "accepted: msg=ab to=luffy state=delivered", "")),
        ({"op": "accepted", "msg_id": "ab", "to": "luffy", "state": "pending",
          "persisted": False},
         (0, "accepted: msg=ab to=luffy state=pending (not stored in SQLite)", "")),
        ({"op": "accepted", "msg_id": "ab", "to": "", "state": "broadcast",
          "persisted": True, "recipients": 3, "reached": 2},
         (0, "accepted: msg=ab to= state=broadcast reached=2/3", "")),
        ({"op": "queued", "msg_id": "ab", "to": "luffy"},
         (0, "queued: luffy is offline; msg=ab delivered on reconnect", "")),
        ({"op": "error", "code": "unknown_peer", "message": "no agent"},
         (1, "", "error: unknown_peer: no agent")),
        ({"op": "error", "code": "ambiguous", "message": "many", "matches": ["a", "b"]},
         (1, "", "error: ambiguous: many (matches: a, b)")),
        ({"op": "error", "code": "name_taken", "message": "taken", "candidates": ["x-2"]},
         (1, "", "error: name_taken: taken (try: x-2)")),
    ])
    def test_every_settling_frame_has_a_stable_description(self, frame, expected):
        assert send.describe_outcome(frame) == expected

    @pytest.mark.parametrize(("welcome", "supported"), [
        ({"capabilities": ACCEPTED}, True),
        ({"capabilities": []}, False),
        ({"capabilities": None}, False),
        ({}, False),
    ])
    def test_only_a_server_that_advertises_accepted_is_expected_to_answer(
        self, welcome, supported,
    ):
        assert send.acks_supported(welcome) is supported


class TestAckTransportFailures:
    async def test_a_sender_that_hung_up_does_not_break_the_accepted_ack(self, bus):
        srv, _, _ = bus

        class _HungUpSocket:
            async def send(self, _data):
                raise websockets.ConnectionClosed(None, None)

        state = SimpleNamespace(capabilities=frozenset(ACCEPTED), ws=_HungUpSocket())

        result = await srv._send_accepted(
            state, {"msg_id": "m1", "to": "luffy"}, "delivered", True,
        )

        assert result is None

    async def test_a_zero_budget_settles_as_no_outcome_without_reading_the_socket(self):
        class _UnreadSocket:
            async def recv(self):
                raise AssertionError("the socket must not be read with no time left")

        assert await send._next_outcome(_UnreadSocket(), 0) is None


class _FakeBus:
    """Hello/welcome server whose answers to `send`/`list` are scripted."""

    def __init__(self, capabilities, answers=(), answer_hello=True):
        self.capabilities = capabilities
        self.answers = list(answers)
        self.answer_hello = answer_hello
        self._server = None

    async def _handler(self, ws):
        async for raw in ws:
            op = json.loads(raw).get("op")
            if op == "hello" and self.answer_hello:
                await ws.send(json.dumps({"op": "welcome", "capabilities": self.capabilities}))
            elif op in ("send", "broadcast", "list"):
                for frame in self.answers:
                    await ws.send(json.dumps(frame))

    async def start(self, port):
        self._server = await websockets.serve(self._handler, "127.0.0.1", port)

    async def stop(self):
        self._server.close()
        await self._server.wait_closed()


@pytest.fixture
def cli_env(monkeypatch, free_port, capsys):
    state = {"session_id": "s1", "nonce": "n", "token": "t",
             "host": "127.0.0.1", "port": free_port, "name": "milk"}
    for module in (send, list_cli):
        monkeypatch.setattr(module.discover, "find_listener_state_with_path",
                            lambda: (state, None))
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    monkeypatch.setattr(shared, "CLIENT_REPLY_TIMEOUT_S", 0.3)
    monkeypatch.setattr(shared, "LEGACY_ERROR_WAIT_S", 0.2)
    return free_port, capsys


def _args(**overrides):
    base = {"all": False, "to": "luffy", "text": "hi", "in_reply_to_message_id": None}
    return Namespace(**{**base, **overrides})


class TestSendCliAgainstScriptedBuses:
    async def test_accepted_is_printed_and_succeeds(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus(ACCEPTED, [
            {"op": "peer_joined", "session_id": "x"},
            {"op": "accepted", "msg_id": "ab", "to": "luffy", "state": "delivered",
             "persisted": True},
        ])
        await fake.start(port)
        try:
            code = await send._run(_args())
        finally:
            await fake.stop()

        assert (code, capsys.readouterr().out) == (
            0, "accepted: msg=ab to=luffy state=delivered\n",
        )

    async def test_error_frame_fails_with_the_reason_on_stderr(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus(ACCEPTED, [
            {"op": "error", "code": "persist_failed", "message": "luffy is offline"},
        ])
        await fake.start(port)
        try:
            code = await send._run(_args())
        finally:
            await fake.stop()

        assert (code, capsys.readouterr().err) == (
            1, "error: persist_failed: luffy is offline\n",
        )

    async def test_silence_from_an_ack_capable_server_is_a_failure(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus(ACCEPTED)
        await fake.start(port)
        try:
            code = await send._run(_args())
        finally:
            await fake.stop()

        assert code == 1
        assert "delivery status unknown" in capsys.readouterr().err

    async def test_silence_from_a_legacy_server_keeps_meaning_success(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus([])
        await fake.start(port)
        try:
            code = await send._run(_args())
        finally:
            await fake.stop()

        assert (code, capsys.readouterr().out) == (0, "")

    async def test_a_server_that_never_answers_hello_does_not_hang_the_sender(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus(ACCEPTED, answer_hello=False)
        await fake.start(port)
        try:
            code = await send._run(_args())
        finally:
            await fake.stop()

        assert code == 1
        assert "did not answer hello" in capsys.readouterr().err

    async def test_connection_refused_is_reported(self, cli_env):
        _, capsys = cli_env

        code = await send._run(_args())

        assert code == 1
        assert "connect failed" in capsys.readouterr().err


class TestListCliTimeouts:
    async def test_a_server_that_never_answers_hello_does_not_hang_list(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus(ACCEPTED, answer_hello=False)
        await fake.start(port)
        try:
            code = await list_cli._run(LIST_ARGS)
        finally:
            await fake.stop()

        assert code == 1
        assert "did not answer hello" in capsys.readouterr().err

    async def test_a_server_that_never_answers_list_does_not_hang_list(self, cli_env):
        port, capsys = cli_env
        fake = _FakeBus(ACCEPTED)
        await fake.start(port)
        try:
            code = await list_cli._run(LIST_ARGS)
        finally:
            await fake.stop()

        assert code == 1
        assert "did not answer list" in capsys.readouterr().err

    async def test_connection_refused_is_reported_by_list(self, cli_env):
        _, capsys = cli_env

        code = await list_cli._run(LIST_ARGS)

        assert code == 1
        assert "connect failed" in capsys.readouterr().err
