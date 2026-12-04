"""Messages owed from before the by-name inbox get filed under their name.

The replay only looks at the inbox: a message left without a row would stay
pending forever, with nothing saying so.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from bin import shared, storage
from bin.server import Server
from tests.test_reconnect_resend import _connect_and_collect, _owed_to_an_absent_agent
from tests.test_resend_and_expiry import (  # noqa: F401  (bus and db are fixtures)
    FUTURE,
    INSIDE_WINDOW,
    OUTSIDE_WINDOW,
    WINDOW_START,
    _second_delivery,
    _store,
    bus,
    db,
)

pytestmark = pytest.mark.usefixtures("no_direct_ttl")


def _legacy(conn, message_id, **row):
    """A message stored the way a build without the inbox left it."""
    _store(conn, message_id, **row)
    conn.execute("delete from inbox where message_id = ?", (message_id,))
    conn.commit()


def _filed(conn):
    return {
        r["message_id"]: (r["recipient_name"], r["accepted_at"], r["expires_at"], r["delivered_at"])
        for r in conn.execute("select * from inbox")
    }


class TestWhatGetsBackfilled:
    @pytest.mark.parametrize(
        "row",
        [
            {"kind": "queued", "created_at": OUTSIDE_WINDOW},
            {"kind": "direct", "created_at": INSIDE_WINDOW},
        ],
    )
    def test_an_owed_message_is_filed_with_its_own_dates(self, db, row):
        _legacy(db, "m1", expires_at=FUTURE, **row)

        added = storage.backfill_inbox(db, since=WINDOW_START)

        assert added == 1
        assert _filed(db) == {"m1": ("luffy", row["created_at"], FUTURE, None)}

    @pytest.mark.parametrize(
        "row",
        [
            {"kind": "direct", "created_at": OUTSIDE_WINDOW},
            {"kind": "broadcast", "to_name": ""},
            {"kind": "queued", "to_name": ""},
        ],
    )
    def test_what_was_never_owed_to_a_name_is_left_alone(self, db, row):
        _legacy(db, "m1", **row)

        assert (storage.backfill_inbox(db, since=WINDOW_START), _filed(db)) == (0, {})

    @pytest.mark.parametrize("to_name", ["", None])
    def test_a_direct_without_a_recipient_name_is_never_filed(self, db, to_name):
        _legacy(db, "m1", kind="queued")
        db.execute("update messages set to_name = ?", (to_name,))

        assert (storage.backfill_inbox(db, since=WINDOW_START), _filed(db)) == (0, {})

    @pytest.mark.parametrize("state", ["delivered", "read"])
    def test_a_message_some_session_received_is_left_alone(self, db, state):
        _legacy(db, "m1", kind="queued")
        _second_delivery(db, "m1", "later")
        db.execute(
            "update message_deliveries set delivery_state = ? where session_id = 'later'", (state,),
        )

        assert storage.backfill_inbox(db, since=WINDOW_START) == 0

    def test_a_message_with_nothing_pending_is_left_alone(self, db):
        _legacy(db, "m1", kind="queued")
        db.execute("update message_deliveries set delivery_state = 'failed'")

        assert storage.backfill_inbox(db, since=WINDOW_START) == 0

    def test_running_it_again_adds_nothing_and_keeps_the_first_rows(self, db):
        _legacy(db, "m1", kind="queued")
        _legacy(db, "m2", kind="queued", to_name="zoro")
        first = storage.backfill_inbox(db, since=WINDOW_START)
        before = _filed(db)

        second = storage.backfill_inbox(db, since=WINDOW_START)

        assert (first, second, _filed(db)) == (2, 0, before)


class TestReplayCost:
    def test_the_replay_starts_from_the_open_inbox_rows_of_the_name(self, db):
        executed = []
        db.set_trace_callback(executed.append)
        storage.pending_replay_for_agent(db, name="luffy", session_id="s", now=FUTURE)
        db.set_trace_callback(None)

        plan = [row["detail"] for row in db.execute(f"explain query plan {executed[-1]}")]

        assert "idx_inbox_recipient_open (recipient_name=? AND delivered_at=?)" in plan[0]


def _forget_the_inbox(srv):
    srv._store.connection.execute("delete from inbox")
    srv._store.connection.commit()
    srv._inbox_backfilled = False


class TestBackfillOnTheServer:
    async def test_a_failed_backfill_is_said_and_retried_on_the_next_reconnect(
        self, bus, monkeypatch, caplog,
    ):
        srv, port, token = bus
        await _owed_to_an_absent_agent(srv, port, token, kind="queued", created_at=OUTSIDE_WINDOW)
        _forget_the_inbox(srv)
        real = storage.backfill_inbox

        def broken(*args, **kwargs):
            raise RuntimeError("disk full near secret text")

        monkeypatch.setattr(storage, "backfill_inbox", broken)
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            while_broken = await _connect_and_collect(srv, port, token, "luffy")
        monkeypatch.setattr(storage, "backfill_inbox", real)
        after = await _connect_and_collect(srv, port, token, "luffy")

        assert (while_broken, after) == ([], ["owed01"])
        assert "sqlite inbox backfill failed, will retry: RuntimeError" in caplog.text
        assert "secret text" not in caplog.text

    async def test_once_done_it_does_not_run_again(self, bus, monkeypatch):
        srv, port, token = bus
        calls = []
        monkeypatch.setattr(storage, "backfill_inbox", lambda *a, **k: calls.append(k) or 0)

        await _connect_and_collect(srv, port, token, "luffy")

        assert calls == []

    async def test_a_message_stored_before_the_inbox_reaches_its_agent_after_a_restart(
        self, tmp_data_dir, free_port, caplog,
    ):
        shared.secure_dir(tmp_data_dir)
        token = shared.ensure_token(shared.token_path())
        seeded = storage.connect(storage.db_path())
        storage.upsert_session(
            seeded, session_id="gone", name="luffy", label="claude", cwd="/tmp", pid=1,
            connected_at=OUTSIDE_WINDOW, last_seen_at=OUTSIDE_WINDOW,
        )
        _legacy(seeded, "owed01", kind="queued", created_at=OUTSIDE_WINDOW, session="gone")
        seeded.commit()
        seeded.close()
        srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
        with caplog.at_level(logging.INFO, logger="interagents.server"):
            task = asyncio.create_task(srv.serve())
            await srv.wait_ready()
            first = await _connect_and_collect(srv, free_port, token, "luffy")
            second = await _connect_and_collect(srv, free_port, token, "luffy")
        srv.stop()
        await asyncio.wait_for(task, timeout=3.0)

        assert (first, second) == (["owed01"], [])
        assert "filed 1 owed message(s) under their recipient's name" in caplog.text
