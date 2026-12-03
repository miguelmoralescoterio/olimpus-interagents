"""The trail a purge leaves: what left, from which table, up to what age, and how
each cycle ended. A zero has to be a measured zero, and a failure has to show."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from bin import bootstrap, events, maintenance, retention, storage
from bin import server as server_module
from bin.server import Server

NOTHING = "messages=0,message_deliveries=0,inbox=0,sessions=0"
BODY = "token canary-7731 do not record"


def _ago(days: float) -> str:
    return (datetime.now(tz=timezone.utc) - timedelta(days=days)).isoformat()


@pytest.fixture
def server(tmp_data_dir):
    built = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
    built._store = bootstrap.open_store()
    built._open_event_log()
    yield built
    built._store.close()


def _message(server, message_id, *, days=90, recipients=("rcpt",)):
    server._store.store_message(
        message_id=message_id, kind="broadcast", from_session_id="sender",
        from_name="milk", from_agent="claude", text=BODY, created_at=_ago(days),
        recipients=list(recipients), to_name="",
    )


def _sql(server, statement, *params):
    with server._store.connection as conn:
        return [tuple(row) for row in conn.execute(statement, params)]


def _trail(server):
    return _sql(server, "select kind, code, count, detail from events "
                        "where kind like '%purge%' order by id")


def _set(server, key, value):
    _sql(server, "update settings set value = ? where key = ?", value, key)


def _count(server, table):
    return _sql(server, f"select count(*) from {table}")[0][0]


def _forbid(server, name, when):
    _sql(server, f"create trigger {name} before {when} "
                 "begin select raise(abort, 'forced'); end")


async def _cycle(server):
    await server._purge_once()
    server._purge_events_once()


async def test_a_cycle_with_nothing_to_purge_records_a_measured_zero(server):
    _message(server, "aa01", days=1)

    await _cycle(server)

    assert _trail(server) == [
        ("history_purge", "ok", 0, NOTHING), ("event_purge", "ok", 0, "events=0")]
    assert all(row[0] for row in _sql(server, "select cutoff from events"))
    assert _count(server, "messages") == 1


async def test_what_left_is_recorded_by_table_with_its_boundary(server):
    _message(server, "aa01", recipients=("r1", "r2"))

    await server._purge_once()

    gone = "messages=1,message_deliveries=2,inbox=0,sessions=0"
    assert _trail(server) == [
        ("purge_deleted", "", 3, gone), ("history_purge", "ok", 3, gone)]
    boundaries = [row[0] for row in _sql(server, "select cutoff from events order by id")]
    assert _ago(61) < boundaries[0] < _ago(59)
    assert boundaries[1] == boundaries[0]
    assert BODY not in str(_sql(server, "select * from events"))


async def test_a_purge_that_fails_halfway_says_so_and_keeps_what_left(server, monkeypatch):
    monkeypatch.setattr(retention, "SLICE_ROWS", 2)
    monkeypatch.setattr(server_module, "PURGE_SLICE_PAUSE_SECONDS", 0)
    _message(server, "aa01", days=100)
    _message(server, "bb02", days=90)
    _forbid(server, "stop_second", "delete on messages when old.id = 'bb02'")

    await server._purge_once()

    gone = "messages=1,message_deliveries=1,inbox=0,sessions=0"
    assert _trail(server) == [
        ("purge_deleted", "", 2, gone), ("history_purge", "failed", 2, gone)]
    assert _sql(server, "select id from messages") == [("bb02",)]
    assert _count(server, "message_deliveries") == 1


async def test_a_purge_that_fails_before_deleting_is_not_a_measured_zero(server):
    _message(server, "aa01")
    _forbid(server, "stop_all", "delete on messages")

    await server._purge_once()

    assert _trail(server) == [("history_purge", "failed", 0, "")]
    assert _count(server, "messages") == 1


async def test_nothing_leaves_when_the_row_that_accounts_for_it_cannot_be_written(server):
    _message(server, "aa01")
    _forbid(server, "no_account", "insert on events when new.kind = 'purge_deleted'")

    await server._purge_once()

    assert _trail(server) == [("history_purge", "failed", 0, "")]
    assert (_count(server, "messages"), _count(server, "message_deliveries")) == (1, 1)


async def test_a_trail_that_cannot_be_written_at_all_is_counted_outside_the_database(server):
    _forbid(server, "mute", "insert on events")

    await server._purge_once()

    assert _trail(server) == []
    assert bootstrap.open_failure_trace().read().count == 1


@pytest.mark.parametrize("key, value, history, event_log", [
    ("purge_interval_minutes", "0", "skipped", "ok"),
    ("retention_days", "0", "disabled", "ok"),
    ("events_retention_days", "0", "ok", "disabled"),
    ("retention_days", "x", "skipped", "skipped"),
])
async def test_a_cycle_that_did_not_measure_is_not_recorded_as_ok(
    server, key, value, history, event_log,
):
    _set(server, key, value)

    await _cycle(server)

    assert [row[:2] for row in _trail(server)] == [
        ("history_purge", history), ("event_purge", event_log)]


async def test_a_cycle_cut_by_a_stop_is_recorded_as_interrupted(server, monkeypatch):
    monkeypatch.setattr(retention, "SLICE_ROWS", 2)
    monkeypatch.setattr(server_module, "PURGE_SLICE_PAUSE_SECONDS", 60)
    _message(server, "aa01", days=100)
    _message(server, "bb02", days=90)
    task = asyncio.create_task(server._purge_once())
    await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [row[:3] for row in _trail(server)] == [
        ("purge_deleted", "", 2), ("history_purge", "interrupted", 2)]


def _old_events(server, how_many):
    for _ in range(how_many):
        _sql(server, "insert into events (at, kind) values (?, 'server_started')", _ago(400))


def test_the_event_log_accounts_for_its_own_purge(server):
    _old_events(server, 3)

    server._purge_events_once()

    assert _trail(server) == [
        ("purge_deleted", "", 3, "events=3"), ("event_purge", "ok", 3, "events=3")]


def test_a_failing_event_purge_leaves_a_row(server):
    _old_events(server, 1)
    _forbid(server, "keep_events", "delete on events")

    server._purge_events_once()

    assert _trail(server) == [("event_purge", "failed", 0, "")]


def _pending_in_october(server):
    server._store.store_message(
        message_id="cc03", kind="broadcast", from_session_id="sender", from_name="milk",
        from_agent="claude", text=BODY, created_at="2026-10-15T00:00:00+00:00",
        recipients=["r1", "r2"], to_name="",
    )


def _purge_by_hand():
    return maintenance.main(
        ["purge-pending", "--since", "2026-10-01", "--before", "2026-11-01", "--yes"])


@pytest.mark.parametrize("broken, code, expected", [
    (False, 0, [
        ("purge_deleted", "", 2, "message_deliveries=2"),
        ("manual_purge", "ok", 2, "message_deliveries=2")]),
    (True, 1, [("manual_purge", "failed", 0, "")]),
])
def test_a_purge_by_hand_leaves_the_same_trail(server, broken, code, expected):
    _pending_in_october(server)
    if broken:
        _forbid(server, "stop_manual", "delete on message_deliveries")

    assert _purge_by_hand() == code

    assert _trail(server) == expected


async def test_the_events_command_shows_a_zero_as_a_zero(server, capsys):
    await server._purge_once()
    server._record("server_started")

    assert events.main([]) == 0

    purge, started = capsys.readouterr().out.splitlines()[1:]
    assert f" 0 {NOTHING} cutoff=" in purge
    assert started.endswith(" -")


def test_an_event_log_from_before_gains_the_columns_and_old_inserts_still_work(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "create table events (id integer primary key autoincrement, at text not null, "
            "kind text not null, agent text not null default '', session_id text not null "
            "default '', message_id text not null default '', count integer not null "
            "default 0, code text not null default '')")
    conn.close()

    upgraded = storage.connect(path)
    upgraded.execute("insert into events (at, kind) values ('2026-01-01', 'server_started')")
    rows = storage.recent_events(upgraded, limit=5)
    upgraded.close()

    assert [(r.kind, r.detail, r.cutoff) for r in rows] == [("server_started", "", "")]


async def test_a_cycle_adds_up_its_slices_even_when_a_message_is_split(server, monkeypatch):
    monkeypatch.setattr(retention, "SLICE_ROWS", 4)
    monkeypatch.setattr(server_module, "PURGE_SLICE_PAUSE_SECONDS", 0)
    _message(server, "aa01", recipients=[f"r{n}" for n in range(6)])
    before = _count(server, "messages") + _count(server, "message_deliveries")

    await server._purge_once()

    assert _trail(server) == [
        ("purge_deleted", "", 4, "messages=0,message_deliveries=4,inbox=0,sessions=0"),
        ("purge_deleted", "", 3, "messages=1,message_deliveries=2,inbox=0,sessions=0"),
        ("history_purge", "ok", 7, "messages=1,message_deliveries=6,inbox=0,sessions=0"),
    ]
    assert before == 7


def test_inbox_rows_that_leave_ahead_of_their_message_are_counted(server):
    _message(server, "aa01", recipients=("r1", "r2"))
    _sql(server, "insert into inbox (message_id, recipient_name, accepted_at) "
                 "values ('aa01', 'luffy', ?)", _ago(90))

    server._store.purge_older_than(60, 3)

    assert _sql(server, "select count, detail from events") == [
        (len(("r1", "luffy")), "messages=0,message_deliveries=1,inbox=1,sessions=0")]
    assert _count(server, "message_deliveries") == 1
