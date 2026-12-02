"""Resend of undelivered directs on reconnect, and expiry of stale pulses.

Every case pins an exact outcome: which message arrives, which delivery state
each row ends in and which trace an expired pulse leaves behind.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone

import pytest
import websockets

from bin import shared, storage
from bin.server import Server

NOW = "2026-11-02T12:00:00+00:00"
WINDOW_START = "2026-11-01T12:00:00+00:00"
INSIDE_WINDOW = "2026-11-02T10:00:00+00:00"
OUTSIDE_WINDOW = "2026-10-20T10:00:00+00:00"
PAST = "2026-11-02T11:00:00+00:00"
FUTURE = "2026-11-02T13:00:00+00:00"
PULSE_TEXT = "pulse: respondé SOLO si hay bloqueo"
SILENCE_S = 0.5
POLL_STEP_S = 0.02
POLL_LIMIT_S = 3.0
TTL_S = 3600


@pytest.fixture
def db(tmp_data_dir):
    conn = storage.connect(tmp_data_dir / "interagents.sqlite3")
    yield conn
    conn.close()


def _store(conn, message_id, *, kind="direct", created_at=INSIDE_WINDOW, session="old",
           to_name="luffy", text=None, expires_at=None):
    storage.store_message(
        conn, message_id=message_id, kind=kind, from_session_id="sender",
        from_name="milk", from_agent="claude", text=text or f"text {message_id}",
        created_at=created_at, recipients=[session], to_session_id=session,
        to_name=to_name, expires_at=expires_at,
    )


def _deliveries(conn, message_id):
    return {
        r["session_id"]: (r["delivery_state"], r["disposition"], r["failure_reason"], r["failed_at"])
        for r in conn.execute(
            "select * from message_deliveries where message_id = ?", (message_id,),
        )
    }


class TestPulseExpiryTime:
    @pytest.mark.parametrize(
        ("text", "ttl", "expected"),
        [
            (PULSE_TEXT, TTL_S, "2026-11-02T13:00:00+00:00"),
            ("  PULSE: ping", TTL_S, "2026-11-02T13:00:00+00:00"),
            ("status: pulse: ping", TTL_S, None),
            ("task: review #12", TTL_S, None),
            (PULSE_TEXT, 0, None),
        ],
    )
    def test_only_pulses_get_an_expiry_and_zero_disables_it(self, text, ttl, expected):
        assert storage.pulse_expires_at(text, NOW, ttl) == expected


class TestReplayQuery:
    def _ids(self, conn, session="new"):
        rows = storage.pending_replay_for_session(
            conn, session_id=session, now=NOW, since=WINDOW_START,
        )
        return [r["id"] for r in rows]

    def test_undelivered_direct_inside_the_window_is_owed(self, db):
        _store(db, "fresh", session="new")

        assert self._ids(db) == ["fresh"]

    def test_direct_older_than_the_window_is_not_owed(self, db):
        _store(db, "stale", session="new", created_at=OUTSIDE_WINDOW)

        assert self._ids(db) == []

    def test_queued_message_is_owed_however_old(self, db):
        _store(db, "queued-old", session="new", kind=storage.QUEUED_KIND,
               created_at=OUTSIDE_WINDOW)

        assert self._ids(db) == ["queued-old"]

    @pytest.mark.parametrize("received_state", ["delivered", "read"])
    def test_direct_already_received_by_another_session_is_not_owed(self, db, received_state):
        _store(db, "seen", session="old")
        storage.catch_up_direct(db, session_id="new", name="luffy", since=WINDOW_START)
        mark = storage.mark_delivered if received_state == "delivered" else storage.mark_read
        stamp = {"delivered": "delivered_at", "read": "read_at"}[received_state]
        mark(db, message_id="seen", session_id="old", **{stamp: INSIDE_WINDOW})

        assert self._ids(db) == []

    def test_broadcast_is_never_replayed(self, db):
        _store(db, "bcast", session="new", kind="broadcast")

        assert self._ids(db) == []

    @pytest.mark.parametrize(
        ("expires_at", "owed"),
        [(PAST, False), (NOW, True), (FUTURE, True), (None, True)],
    )
    def test_expiry_boundary_is_inclusive_of_now(self, db, expires_at, owed):
        _store(db, "pulse", session="new", kind=storage.QUEUED_KIND, expires_at=expires_at)

        assert self._ids(db) == (["pulse"] if owed else [])

    def test_oldest_first_and_limit_applies(self, db):
        _store(db, "b", session="new", created_at="2026-11-02T10:05:00+00:00")
        _store(db, "a", session="new", created_at="2026-11-02T10:00:00+00:00")
        _store(db, "c", session="new", created_at="2026-11-02T10:10:00+00:00")

        rows = storage.pending_replay_for_session(
            db, session_id="new", now=NOW, since=WINDOW_START, limit=2,
        )

        assert [r["id"] for r in rows] == ["a", "b"]


class TestExpireUndelivered:
    def test_expired_pulse_is_closed_and_leaves_a_trace(self, db):
        _store(db, "p1", kind=storage.QUEUED_KIND, text=PULSE_TEXT, expires_at=PAST)

        closed = storage.expire_undelivered(db, now=NOW)

        assert closed == ["p1"]
        assert _deliveries(db, "p1") == {"old": ("failed", "failed", "expired", NOW)}
        assert storage.get_message(db, message_id="p1")["text"] == PULSE_TEXT

    def test_every_pending_delivery_of_the_message_is_closed(self, db):
        _store(db, "p1", text=PULSE_TEXT, expires_at=PAST)
        storage.catch_up_direct(db, session_id="new", name="luffy", since=WINDOW_START)

        storage.expire_undelivered(db, now=NOW)

        assert {s: v[0] for s, v in _deliveries(db, "p1").items()} == {
            "old": "failed", "new": "failed",
        }

    def test_closing_twice_reports_nothing_the_second_time(self, db):
        _store(db, "p1", expires_at=PAST)
        storage.expire_undelivered(db, now=NOW)

        assert storage.expire_undelivered(db, now=NOW) == []

    @pytest.mark.parametrize(
        ("expires_at", "age_label"),
        [(NOW, "expiring exactly now"), (FUTURE, "not yet expired"), (None, "no expiry")],
    )
    def test_message_not_past_its_expiry_stays_pending(self, db, expires_at, age_label):
        _store(db, "p1", created_at=OUTSIDE_WINDOW, expires_at=expires_at)

        closed = storage.expire_undelivered(db, now=NOW)

        assert (closed, _deliveries(db, "p1")["old"][0]) == ([], "pending"), age_label

    @pytest.mark.parametrize("received_state", ["delivered", "read"])
    def test_message_received_by_a_session_is_not_closed(self, db, received_state):
        _store(db, "p1", expires_at=PAST)
        storage.catch_up_direct(db, session_id="new", name="luffy", since=WINDOW_START)
        if received_state == "delivered":
            storage.mark_delivered(db, message_id="p1", session_id="old", delivered_at=PAST)
        else:
            storage.mark_read(db, message_id="p1", session_id="old", read_at=PAST)

        closed = storage.expire_undelivered(db, now=NOW)

        assert (closed, _deliveries(db, "p1")["new"][0]) == ([], "pending")

    def test_name_filter_leaves_other_agents_alone(self, db):
        _store(db, "mine", to_name="luffy", expires_at=PAST)
        _store(db, "theirs", to_name="zoro", expires_at=PAST)

        closed = storage.expire_undelivered(db, now=NOW, name="luffy")

        assert (closed, _deliveries(db, "theirs")["old"][0]) == (["mine"], "pending")

    def test_expired_broadcast_is_not_touched(self, db):
        _store(db, "bcast", kind="broadcast", to_name="", expires_at=PAST)

        assert storage.expire_undelivered(db, now=NOW) == []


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


@pytest.fixture
def fast_sweep(monkeypatch):
    monkeypatch.setenv("INTERAGENTS_EXPIRY_SWEEP_SECONDS", "0.05")


async def _agent(port, token, name, label="claude"):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/", max_size=shared.WS_FRAME_CAP)
    sid = str(uuid.uuid4())
    await ws.send(json.dumps({
        "op": "hello", "session_id": sid, "name": name, "label": label,
        "cwd": "/tmp", "pid": 1, "role": shared.Role.AGENT.value, "token": token,
    }))
    welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
    assert welcome["op"] == "welcome", welcome
    return ws, sid


async def _next(ws, op, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        if frame.get("op") in (op, "error"):
            return frame


async def _no_msg(ws):
    try:
        while True:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=SILENCE_S))
            if frame.get("op") == "msg":
                return frame
    except asyncio.TimeoutError:
        return None


async def _until(predicate):
    deadline = asyncio.get_running_loop().time() + POLL_LIMIT_S
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached in time"
        await asyncio.sleep(POLL_STEP_S)


async def _leave(srv, ws, sid):
    await ws.close()
    await _until(lambda: sid not in srv._registry)


def _state(srv, message_id, session_id):
    return _deliveries(srv._store.connection, message_id).get(session_id, (None,))[0]


def _fail_pushes(srv, monkeypatch, *, only_text=None):
    original = srv._safe_send

    async def flaky(target, msg):
        if msg.get("op") == "msg" and only_text in (None, msg.get("text")):
            return False
        return await original(target, msg)

    monkeypatch.setattr(srv, "_safe_send", flaky)
    return original


async def _send(sender, to, text):
    await sender.send(json.dumps({"op": "send", "to": to, "text": text}))


class TestResendOnReconnect:
    async def test_direct_whose_push_failed_arrives_once_on_reconnect(self, bus, monkeypatch):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        target, old_sid = await _agent(port, token, "luffy")
        original = _fail_pushes(srv, monkeypatch, only_text="review #12")
        try:
            await _send(sender, "luffy", "review #12")
            await _until(lambda: _state(srv, _last_id(srv), old_sid) == "pending")
            msg_id = _last_id(srv)
            monkeypatch.setattr(srv, "_safe_send", original)
            await _leave(srv, target, old_sid)

            rearmed, new_sid = await _agent(port, token, "luffy")
            replayed = await _next(rearmed, "msg")
            await _leave(srv, rearmed, new_sid)
            again, _ = await _agent(port, token, "luffy")
            duplicate = await _no_msg(again)
            await again.close()
        finally:
            await sender.close()

        assert (replayed["msg_id"], replayed["text"], replayed["queued"]) == (
            msg_id, "review #12", True,
        )
        assert _state(srv, msg_id, new_sid) == "read"
        assert duplicate is None, "a resent direct must not come back on the next re-arm"

    async def test_direct_already_received_by_a_non_live_agent_is_not_resent(self, bus):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        target, old_sid = await _agent(port, token, "luffy", label="codex")
        try:
            await _send(sender, "luffy", "ping")
            first = await _next(target, "msg")
            await _leave(srv, target, old_sid)
            rearmed, _ = await _agent(port, token, "luffy", label="codex")
            repeat = await _no_msg(rearmed)
            await rearmed.close()
        finally:
            await sender.close()

        assert (first["text"], repeat) == ("ping", None)

    async def test_direct_outside_the_window_is_not_resent_but_a_fresh_one_is(self, bus):
        srv, port, token = bus
        srv._direct_catchup_seconds = 3600
        old, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, old, old_sid)
        stale_at = "2020-01-01T00:00:00+00:00"
        fresh_at = storage_now()
        _store(srv._store.connection, "stale01", session=old_sid, created_at=stale_at)
        _store(srv._store.connection, "fresh01", session=old_sid, created_at=fresh_at)

        rearmed, _ = await _agent(port, token, "luffy")
        frame = await _next(rearmed, "msg")
        extra = await _no_msg(rearmed)
        await rearmed.close()

        assert (frame["msg_id"], extra) == ("fresh01", None)

    async def test_window_of_zero_resends_a_direct_of_any_age(self, bus):
        srv, port, token = bus
        srv._direct_catchup_seconds = 0
        old, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, old, old_sid)
        _store(srv._store.connection, "ancient1", session=old_sid, created_at="2020-01-01T00:00:00+00:00")

        rearmed, _ = await _agent(port, token, "luffy")
        frame = await _next(rearmed, "msg")
        await rearmed.close()

        assert frame["msg_id"] == "ancient1"

    async def test_replay_enforces_the_window_even_if_catch_up_attached_a_stale_direct(
        self, bus, monkeypatch,
    ):
        srv, port, token = bus
        srv._direct_catchup_seconds = 3600
        old, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, old, old_sid)
        _store(srv._store.connection, "stale01", session=old_sid, created_at="2020-01-01T00:00:00+00:00")
        _store(srv._store.connection, "fresh01", session=old_sid, created_at=storage_now())

        def attach_everything(state):
            storage.catch_up_direct(srv._store.connection, session_id=state.session_id, name=state.name, since="")

        monkeypatch.setattr(srv, "_catch_up_direct", attach_everything)
        rearmed, new_sid = await _agent(port, token, "luffy")
        frame = await _next(rearmed, "msg")
        extra = await _no_msg(rearmed)
        await rearmed.close()

        assert (frame["msg_id"], extra, _state(srv, "stale01", new_sid)) == (
            "fresh01", None, "pending",
        )

    async def test_failed_lookup_leaves_the_message_pending_for_the_next_reconnect(
        self, bus, monkeypatch, caplog,
    ):
        srv, port, token = bus
        old, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, old, old_sid)
        _store(srv._store.connection, "owed01", session=old_sid, created_at=storage_now())
        real = storage.pending_replay_for_session

        def broken(*args, **kwargs):
            raise RuntimeError("db locked")

        monkeypatch.setattr(storage, "pending_replay_for_session", broken)
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            blind, blind_sid = await _agent(port, token, "luffy")
            nothing = await _no_msg(blind)
        await _leave(srv, blind, blind_sid)
        monkeypatch.setattr(storage, "pending_replay_for_session", real)
        healthy, healthy_sid = await _agent(port, token, "luffy")
        frame = await _next(healthy, "msg")
        await healthy.close()

        assert nothing is None
        assert "sqlite replay lookup failed: db locked" in caplog.text
        assert (frame["msg_id"], _state(srv, "owed01", blind_sid)) == ("owed01", "pending")

    async def test_failed_push_during_replay_keeps_the_row_pending(self, bus, monkeypatch):
        srv, port, token = bus
        old, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, old, old_sid)
        _store(srv._store.connection, "owed01", session=old_sid, created_at=storage_now())
        original = _fail_pushes(srv, monkeypatch)

        first, first_sid = await _agent(port, token, "luffy")
        silent = await _no_msg(first)
        state_after_failure = _state(srv, "owed01", first_sid)
        monkeypatch.setattr(srv, "_safe_send", original)
        await _leave(srv, first, first_sid)
        second, second_sid = await _agent(port, token, "luffy")
        frame = await _next(second, "msg")
        await second.close()

        assert (silent, state_after_failure) == (None, "pending")
        assert (frame["msg_id"], _state(srv, "owed01", second_sid)) == ("owed01", "read")


def storage_now():
    return datetime.now(tz=timezone.utc).isoformat()


def _last_id(srv):
    row = srv._store.connection.execute("select id from messages order by seq desc limit 1").fetchone()
    return row["id"] if row else None


def _expire_now(srv, message_id):
    srv._store.connection.execute(
        "update messages set expires_at = '2000-01-01T00:00:00+00:00' where id = ?",
        (message_id,),
    )
    srv._store.connection.commit()


def _expires_at(srv, message_id):
    row = srv._store.connection.execute("select expires_at from messages where id = ?", (message_id,)).fetchone()
    return row["expires_at"]


class TestPulseExpiry:
    async def test_pulse_to_offline_agent_is_stored_with_an_expiry_and_expires_unseen(self, bus):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        target, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, target, old_sid)
        try:
            await _send(sender, "luffy", PULSE_TEXT)
            ack = await _next(sender, "queued")
        finally:
            await sender.close()
        msg_id = ack["msg_id"]
        stored_expiry = _expires_at(srv, msg_id)
        created = srv._store.connection.execute(
            "select created_at from messages where id = ?", (msg_id,),
        ).fetchone()["created_at"]
        _expire_now(srv, msg_id)

        rearmed, new_sid = await _agent(port, token, "luffy")
        arrived = await _no_msg(rearmed)
        await rearmed.close()

        assert stored_expiry == storage.pulse_expires_at(PULSE_TEXT, created, 3600)
        assert arrived is None
        assert _deliveries(srv._store.connection, msg_id)[old_sid][:3] == ("failed", "failed", "expired")
        assert _deliveries(srv._store.connection, msg_id).get(new_sid) is None
        assert storage.get_message(srv._store.connection, message_id=msg_id)["text"] == PULSE_TEXT

    async def test_expired_pulse_is_not_pushed_even_when_the_sweep_fails(self, bus, monkeypatch):
        srv, port, token = bus
        old, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, old, old_sid)
        _store(srv._store.connection, "p1", kind=storage.QUEUED_KIND, text=PULSE_TEXT,
               created_at=storage_now(), session=old_sid, expires_at=PAST)

        def broken(*args, **kwargs):
            raise RuntimeError("db locked")

        monkeypatch.setattr(storage, "expire_undelivered", broken)
        rearmed, new_sid = await _agent(port, token, "luffy")
        arrived = await _no_msg(rearmed)
        await rearmed.close()

        assert (arrived, _state(srv, "p1", new_sid)) == (None, "pending")

    async def test_pulse_not_yet_expired_is_delivered_on_reconnect(self, bus):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        target, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, target, old_sid)
        try:
            await _send(sender, "luffy", PULSE_TEXT)
            ack = await _next(sender, "queued")
        finally:
            await sender.close()

        rearmed, new_sid = await _agent(port, token, "luffy")
        frame = await _next(rearmed, "msg")
        await rearmed.close()

        assert (frame["msg_id"], _state(srv, ack["msg_id"], new_sid)) == (ack["msg_id"], "read")

    async def test_ordinary_message_to_offline_agent_never_expires(self, bus):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        target, old_sid = await _agent(port, token, "luffy")
        await _leave(srv, target, old_sid)
        try:
            await _send(sender, "luffy", "task: review #12")
            ack = await _next(sender, "queued")
        finally:
            await sender.close()

        rearmed, _ = await _agent(port, token, "luffy")
        frame = await _next(rearmed, "msg")
        await rearmed.close()

        assert (_expires_at(srv, ack["msg_id"]), frame["text"]) == (None, "task: review #12")

    async def test_pulse_with_a_failed_push_to_a_connected_agent_expires_with_a_trace(
        self, bus, monkeypatch,
    ):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        target, old_sid = await _agent(port, token, "luffy")
        _fail_pushes(srv, monkeypatch)
        try:
            await _send(sender, "luffy", PULSE_TEXT)
            await _until(lambda: _state(srv, _last_id(srv), old_sid) == "pending")
        finally:
            await sender.close()
        msg_id = _last_id(srv)
        _expire_now(srv, msg_id)

        srv._expire_undelivered()

        assert _deliveries(srv._store.connection, msg_id)[old_sid][:3] == ("failed", "failed", "expired")
        await target.close()

    async def test_broadcast_pulse_is_never_given_an_expiry(self, bus):
        srv, port, token = bus
        sender, _ = await _agent(port, token, "milk")
        listener, _ = await _agent(port, token, "luffy")
        try:
            await sender.send(json.dumps({"op": "broadcast", "text": PULSE_TEXT}))
            frame = await _next(listener, "msg")
        finally:
            await sender.close()
            await listener.close()

        assert _expires_at(srv, frame["msg_id"]) is None

    async def test_sweep_loop_closes_a_pulse_whose_agent_never_returns(self, fast_sweep, bus):
        srv, _, _ = bus
        _store(srv._store.connection, "p1", kind=storage.QUEUED_KIND, text=PULSE_TEXT, expires_at=PAST)

        await _until(lambda: _state(srv, "p1", "old") == "failed")

        assert _deliveries(srv._store.connection, "p1")["old"][:3] == ("failed", "failed", "expired")

    async def test_sweep_loop_is_off_when_the_interval_is_zero(self, bus):
        srv, _, _ = bus
        srv._expiry_sweep_seconds = 0

        result = await asyncio.wait_for(srv._expiry_sweep_loop(), timeout=1.0)

        assert result is None

    async def test_pulse_that_expired_while_the_bus_was_down_is_closed_at_startup(
        self, tmp_data_dir, free_port,
    ):
        shared.secure_dir(tmp_data_dir)
        shared.ensure_token(shared.token_path())
        seed = storage.connect(tmp_data_dir / "interagents.sqlite3")
        _store(seed, "p1", kind=storage.QUEUED_KIND, text=PULSE_TEXT, expires_at=PAST)
        seed.close()
        srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
        task = asyncio.create_task(srv.serve())
        await srv.wait_ready()
        try:
            state = _deliveries(srv._store.connection, "p1")["old"][:3]
        finally:
            srv.stop()
            await asyncio.wait_for(task, timeout=2.0)

        assert state == ("failed", "failed", "expired")

    async def test_failed_sweep_is_logged_and_leaves_the_pulse_pending(
        self, bus, monkeypatch, caplog,
    ):
        srv, _, _ = bus
        _store(srv._store.connection, "p1", kind=storage.QUEUED_KIND, text=PULSE_TEXT, expires_at=PAST)

        def broken(*args, **kwargs):
            raise RuntimeError("db locked")

        monkeypatch.setattr(storage, "expire_undelivered", broken)
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            srv._expire_undelivered()

        assert "sqlite expiry sweep failed: db locked" in caplog.text
        assert _state(srv, "p1", "old") == "pending"

    async def test_sweep_without_sqlite_does_nothing(self, bus):
        srv, _, _ = bus
        srv._store.close()()
        srv._store = None

        assert srv._expire_undelivered() is None

    async def test_expiry_is_logged_with_the_closed_message_ids(self, bus, caplog):
        srv, _, _ = bus
        _store(srv._store.connection, "p1", kind=storage.QUEUED_KIND, text=PULSE_TEXT, expires_at=PAST)

        with caplog.at_level(logging.INFO, logger="interagents.server"):
            srv._expire_undelivered()

        assert "expired 1 undelivered message(s): p1" in caplog.text
