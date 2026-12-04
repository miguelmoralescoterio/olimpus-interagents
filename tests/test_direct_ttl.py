"""A direct nobody received lapses after a limit: decided when reading, never
written, and told once to whoever missed it."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import websockets

from bin import client, drain, shared, storage
from bin.server import Server
from tests.test_resend_and_expiry import _leave, _no_msg, _until, bus  # noqa: F401

TTL = timedelta(seconds=shared.DEFAULT_DIRECT_TTL_SECONDS)
SECOND = timedelta(seconds=1)
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def _ago(delta, now=NOW):
    return (now - delta).isoformat()


def _real_ago(**delta):
    return (datetime.now(tz=timezone.utc) - timedelta(**delta)).isoformat()


def _direct(conn, message_id, *, at, kind="direct", to_name="luffy", session="old",
            expires_at=None):
    storage.store_message(
        conn, message_id=message_id, kind=kind, from_session_id="milk-1", from_name="milk",
        from_agent="claude", text=f"text {message_id}", created_at=at, recipients=[session],
        to_session_id=session, to_name=to_name, expires_at=expires_at,
    )


@pytest.fixture
def db(tmp_data_dir):
    conn = storage.connect(tmp_data_dir / "interagents.sqlite3")
    storage.agent_joined(conn, name="luffy", label="claude", session_id="old",
                         at=_ago(timedelta(days=30)))
    _direct(conn, "fresh", at=_ago(TTL - SECOND))
    _direct(conn, "stale", at=_ago(TTL + SECOND))
    _direct(conn, "queued-stale", at=_ago(timedelta(days=7)), kind=storage.QUEUED_KIND)
    yield conn
    conn.close()


def _replayed(conn):
    return sorted(r["id"] for r in storage.pending_replay_for_agent(
        conn, name="luffy", session_id="new", now=NOW.isoformat()))


def _drained(conn, session_id):
    return sorted(r["id"] for r in storage.pending_inbox(
        conn, session_id=session_id, name="luffy", now=NOW.isoformat()))


def _inbox_states(conn):
    return {r["message_id"]: r["state"] for r in storage.inbox_for_name(
        conn, name="luffy", now=NOW.isoformat())}


def _waiting(conn):
    return storage.undelivered_by_name(
        conn, now=NOW.isoformat(), since=_ago(timedelta(days=60)))["luffy"][0]


EVERY = ["fresh", "queued-stale", "stale"]


@pytest.mark.parametrize("session_id", ["new", "old"])
def test_every_reader_sees_only_what_has_not_lapsed(db, session_id):
    assert _drained(db, session_id) == ["fresh"]
    assert _replayed(db) == ["fresh"]
    assert _inbox_states(db) == {
        "fresh": "accepted", "stale": "expired", "queued-stale": "expired"}
    assert _waiting(db) == 1
    assert storage.unanswered_for_agent(db, name="luffy", now=NOW.isoformat())[0] == 1


@pytest.mark.parametrize("ttl", ["0", str(30 * 86400)])
def test_turning_the_limit_off_or_up_brings_the_lapsed_back(db, monkeypatch, ttl):
    monkeypatch.setenv(shared.DIRECT_TTL_ENV, ttl)

    assert (_drained(db, "new"), _replayed(db), _waiting(db)) == (EVERY, EVERY, 3)
    assert set(_inbox_states(db).values()) == {"accepted"}


def test_lapsing_writes_nothing(db):
    before = list(db.iterdump())

    _drained(db, "old"), _replayed(db), _inbox_states(db)
    storage.expired_unnotified(db, name="luffy", now=NOW.isoformat())
    storage.expire_undelivered(db, now=NOW.isoformat())

    assert list(db.iterdump()) == before


def test_a_stored_expiry_rules_over_the_age_limit(db):
    _direct(db, "long-pulse", at=_ago(timedelta(days=2)),
            expires_at=(NOW + SECOND).isoformat())
    _direct(db, "short-pulse", at=_ago(SECOND), expires_at=_ago(SECOND))

    assert _replayed(db) == ["fresh", "long-pulse"]
    assert _drained(db, "new") == ["fresh", "long-pulse"]
    states = _inbox_states(db)
    assert (states["long-pulse"], states["short-pulse"]) == ("accepted", "expired")


def test_an_old_broadcast_is_still_drained(db):
    storage.store_message(
        db, message_id="all", kind="broadcast", from_session_id="milk-1", from_name="milk",
        from_agent="claude", text="all", created_at=_ago(timedelta(days=2)),
        recipients=["old"])

    assert _drained(db, "old") == ["all", "fresh"]


def test_what_lapsed_is_counted_until_the_recipient_is_told(db):
    _direct(db, "other", at=_ago(timedelta(days=2)), to_name="zoro")
    _direct(db, "read", at=_ago(timedelta(days=2)))
    storage.mark_delivered(db, message_id="read", session_id="old", delivered_at=NOW.isoformat())
    count = lambda: storage.expired_unnotified(db, name="luffy", now=NOW.isoformat())

    first = count()
    marked = storage.mark_expired_notified(db, name="luffy", now=NOW.isoformat())

    assert (first, marked, count()) == (2, 2, 0)
    assert storage.expired_unnotified(db, name="zoro", now=NOW.isoformat()) == 1
    assert storage.mark_expired_notified(db, name="luffy", now=NOW.isoformat()) == 0


def test_what_only_the_limit_holds_back_is_counted(db, monkeypatch):
    _direct(db, "pulse", at=_ago(timedelta(days=2)), expires_at=_ago(timedelta(days=1)))

    held = storage.past_ttl_owed(db, now=NOW.isoformat())
    monkeypatch.setenv(shared.DIRECT_TTL_ENV, "0")

    assert (held, storage.past_ttl_owed(db, now=NOW.isoformat())) == (2, 0)


def test_an_existing_inbox_gains_the_notice_column_once(tmp_data_dir):
    path = tmp_data_dir / "interagents.sqlite3"
    conn = storage.connect(path)
    conn.execute("alter table inbox drop column expired_notified_at")
    conn.commit()
    conn.close()

    for _ in range(2):
        conn = storage.connect(path)
        columns = [r[1] for r in conn.execute("pragma table_info(inbox)")]
        conn.close()

    assert columns.count("expired_notified_at") == 1


@pytest.mark.parametrize("raw, seconds", [
    (None, 21600.0), ("", 21600.0), ("0", 0.0), ("-1", 0.0), ("90", 90.0),
    ("soon", 21600.0), ("1e300", 21600.0), ("nan", 21600.0), ("inf", 21600.0),
])
def test_the_limit_setting(monkeypatch, raw, seconds):
    monkeypatch.delenv(shared.DIRECT_TTL_ENV, raising=False)
    if raw is not None:
        monkeypatch.setenv(shared.DIRECT_TTL_ENV, raw)

    assert shared.direct_ttl_seconds() == seconds


async def _join(port, token, name="luffy", *, notice=True):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/", max_size=shared.WS_FRAME_CAP)
    sid = str(uuid.uuid4())
    await ws.send(json.dumps({
        "op": "hello", "session_id": sid, "name": name, "label": "claude", "cwd": "/tmp",
        "pid": 1, "role": shared.Role.AGENT.value, "token": token,
        "capabilities": [shared.CAP_EXPIRED_NOTICE] if notice else [],
    }))
    welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
    return ws, sid, welcome


async def _received(ws):
    ids = []
    while (frame := await _no_msg(ws)) is not None:
        ids.append(frame["msg_id"])
    return ids


async def _away_with_mail(srv, port, token, *, lapsed=3):
    """`luffy` joins, leaves, and gets mail while away: one fresh, `lapsed` old."""
    ws, sid, _ = await _join(port, token)
    await _leave(srv, ws, sid)
    conn = srv._store.connection
    for n in range(lapsed):
        _direct(conn, f"a1d{n}", at=_real_ago(hours=7), kind=storage.QUEUED_KIND, session=sid)
    _direct(conn, "f0e5", at=_real_ago(minutes=5), kind=storage.QUEUED_KIND, session=sid)


async def _rejoin(srv, port, token, **kwargs):
    ws, sid, welcome = await _join(port, token, **kwargs)
    ids = await _received(ws)
    await _leave(srv, ws, sid)
    return ids, welcome.get("expired")


async def test_a_returning_agent_gets_what_is_current_and_hears_of_the_rest_once(bus):
    srv, port, token = bus
    await _away_with_mail(srv, port, token)

    first = await _rejoin(srv, port, token)
    second = await _rejoin(srv, port, token)

    assert first == (["f0e5"], 3)
    assert second == ([], None)


async def test_a_listener_that_cannot_say_it_does_not_use_up_the_notice(bus):
    srv, port, token = bus
    await _away_with_mail(srv, port, token, lapsed=1)

    old_listener = await _rejoin(srv, port, token, notice=False)
    new_listener = await _rejoin(srv, port, token)

    assert (old_listener[1], new_listener[1]) == (None, 1)


async def test_with_the_limit_off_everything_owed_arrives(bus, monkeypatch):
    srv, port, token = bus
    await _away_with_mail(srv, port, token, lapsed=2)
    monkeypatch.setenv(shared.DIRECT_TTL_ENV, "0")

    ids, told = await _rejoin(srv, port, token)

    assert (sorted(ids), told) == (["a1d0", "a1d1", "f0e5"], None)


@pytest.mark.parametrize("method, told, warning", [
    ("expired_unnotified", [None, None], "sqlite expired count failed: OSError"),
    ("mark_expired_notified", [1, 1], "sqlite expired notice not marked, will repeat: OSError"),
])
async def test_a_notice_that_fails_does_not_stop_the_connection(
    bus, monkeypatch, caplog, method, told, warning,
):
    srv, port, token = bus
    await _away_with_mail(srv, port, token, lapsed=1)

    def fail(**kwargs):
        raise OSError("disk")

    monkeypatch.setattr(srv._store, method, fail)

    got = [(await _rejoin(srv, port, token))[1] for _ in range(2)]

    assert got == told
    assert warning in caplog.messages


class _Held:
    def __init__(self, count=0, error=None):
        self.count, self.error = count, error

    def past_ttl_owed(self, now):
        if self.error:
            raise self.error
        return self.count


@pytest.mark.parametrize("store, expected", [
    (_Held(2825), ["2825 undelivered direct(s) are past the 6 h limit and will not be "
                   "delivered; INTERAGENTS_DIRECT_TTL_SECONDS=0 brings them back"]),
    (_Held(0), []),
    (_Held(error=OSError("disk")), ["sqlite expired count failed: OSError"]),
    (None, []),
])
def test_the_server_says_once_what_the_limit_holds_back(caplog, store, expected):
    server = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
    server._store = store

    with caplog.at_level(logging.INFO, logger="interagents.server"):
        server._log_past_ttl()

    assert [m for m in caplog.messages if "limit" in m or "expired" in m] == expected


async def test_the_server_reports_the_held_back_mail_when_it_starts(
    tmp_data_dir, free_port, caplog,
):
    shared.secure_dir(tmp_data_dir)
    shared.ensure_token(shared.token_path())
    conn = storage.connect()
    _direct(conn, "0ld", at=_real_ago(days=3), kind=storage.QUEUED_KIND)
    conn.close()
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)

    with caplog.at_level(logging.INFO, logger="interagents.server"):
        task = asyncio.create_task(srv.serve())
        await srv.wait_ready()
        srv.stop()
        await asyncio.wait_for(task, timeout=5.0)

    assert any(m.startswith("1 undelivered direct(s) are past") for m in caplog.messages)


async def test_the_listener_prints_how_many_lapsed(bus, monkeypatch, capsys):
    srv, port, token = bus
    await _away_with_mail(srv, port, token, lapsed=2)
    monkeypatch.setattr(client.shared, "verify_server_identity", lambda h, p: True)
    monkeypatch.setattr(client.spawn, "ensure_server_running", lambda *a, **kw: True)
    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", "900123")
    listener = client.Client(
        host="127.0.0.1", port=port, name="luffy", label="claude", idle_shutdown_minutes=10)
    printed = []
    monkeypatch.setattr(client, "_print_line", printed.append)
    task = asyncio.create_task(listener.run())

    await _until(lambda: any("f0e5" in line for line in printed))
    listener.stop()
    await asyncio.wait_for(task, timeout=3.0)

    assert [line for line in printed if "expired" in line] == [
        shared.expired_notice(2, "luffy")]


class TestDrain:
    @pytest.fixture
    def listening(self, tmp_data_dir, monkeypatch):
        state = {"session_id": "luffy-new", "name": "luffy", "listener_pid": 0}
        monkeypatch.setattr(
            drain.discover, "find_listener_state_with_path", lambda: (state, None))
        shared.secure_dir(shared.clients_dir())

    def test_the_notice_is_printed_once_and_peek_does_not_use_it_up(self, listening, capsys):
        conn = storage.connect()
        _direct(conn, "0ld", at=_real_ago(days=3), kind=storage.QUEUED_KIND)
        conn.close()
        notice = shared.expired_notice(1, "luffy")
        runs = []

        for mark_read in (False, True, True):
            drain.drain(limit=10, mark_read=mark_read)
            runs.append(capsys.readouterr().out.splitlines())

        assert runs == [[notice], [notice], []]

    def test_the_log_fallback_skips_a_lapsed_direct_and_keeps_the_rest(
        self, listening, capsys,
    ):
        records = [
            ("old-direct", "direct", _real_ago(hours=7)),
            ("old-all", "broadcast", _real_ago(hours=7)),
            ("new-direct", "direct", _real_ago(minutes=1)),
        ]
        shared.messages_log_path().write_text("".join(
            json.dumps({"msg_id": i, "kind": k, "ts": ts, "to": "luffy", "from": "m",
                        "text": i}) + "\n"
            for i, k, ts in records))

        drain.drain(limit=10)

        out = capsys.readouterr().out
        assert [i for i, _, _ in records if f"msg={i} " in out] == ["old-all", "new-direct"]
