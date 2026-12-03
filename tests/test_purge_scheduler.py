"""The server's purge task: when it runs, what it logs and what it survives.
Every database here lives in a temporary directory."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from bin import retention, shared, storage
from bin.ports import PurgeReport, RetentionSettings
from bin.server import Server

FAST = 0.01
LONG_AGO = (datetime.now(tz=timezone.utc) - timedelta(days=400)).isoformat()


class StubStore:
    """Only what the purge task asks of a store."""

    def __init__(self, *, report=PurgeReport(), events=0, error=None, interval=30):
        self.report, self.events, self.error = report, events, error
        self.settings = RetentionSettings(days=60, batch_limit=5000, interval_minutes=interval)
        self.sweeps = self.event_sweeps = 0

    def retention_settings(self):
        return self.settings

    def purge_older_than(self, days, limit):
        self.sweeps += 1
        if self.error:
            raise self.error
        return self.report

    def purge_events_older_than(self, days, limit):
        self.event_sweeps += 1
        if self.error:
            raise self.error
        return self.events


def _server(store) -> Server:
    server = Server(host="127.0.0.1", port=1, idle_shutdown_minutes=10)
    server._store = store
    return server


def _purge_lines(caplog):
    return [r.getMessage() for r in caplog.records if "purge" in r.getMessage()]


async def _until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(FAST)
    await asyncio.wait_for(poll(), timeout=2.0)


class TestPause:
    @pytest.mark.parametrize("minutes, seconds", [
        (30, 1800.0), (1, 60.0), (0, 1800.0), (-3, 1800.0),
    ])
    def test_the_interval_setting_sets_the_wait(self, minutes, seconds):
        assert retention.next_pause_seconds(StubStore(interval=minutes)) == seconds

    def test_an_unusable_interval_waits_the_default(self, tmp_data_dir):
        store = storage.SqliteMessageStore.open(tmp_data_dir / "interagents.sqlite3")
        with store.connection:
            store.connection.execute(
                "update settings set value = 'soon' where key = 'purge_interval_minutes'")
        try:
            assert retention.next_pause_seconds(store) == retention.DEFAULT_PAUSE_SECONDS
        finally:
            store.close()

    def test_a_store_that_cannot_be_read_waits_the_default_and_says_so(self, caplog):
        class Broken(StubStore):
            def retention_settings(self):
                raise sqlite3.OperationalError("secret detail")

        pause = _server(Broken())._purge_pause_seconds()

        assert pause == retention.DEFAULT_PAUSE_SECONDS
        assert _purge_lines(caplog) == ["purge settings unreadable: OperationalError"]


class TestOneSweep:
    def test_the_log_line_carries_counts_only(self, caplog):
        caplog.set_level(logging.INFO)
        report = PurgeReport(
            deleted=12, purged_unread=2, purged_undelivered=3, remaining=5000,
            took_ms=7, older_than_days=60, remaining_capped=True,
        )

        _server(StubStore(report=report))._purge_once()

        assert _purge_lines(caplog) == [
            "purge: deleted=12 older_than=60d purged_undelivered=3 purged_unread=2 "
            "remaining=5000+ took=7ms",
        ]

    def test_an_exact_remaining_count_has_no_plus(self, caplog):
        caplog.set_level(logging.INFO)

        _server(StubStore(report=PurgeReport(deleted=1, remaining=4)))._purge_once()

        assert "remaining=4 took" in _purge_lines(caplog)[0]

    def test_a_sweep_with_nothing_to_do_is_silent(self, caplog):
        caplog.set_level(logging.INFO)
        server = _server(StubStore())

        server._purge_once()
        server._purge_events_once()

        assert _purge_lines(caplog) == []

    def test_removed_events_are_logged_by_count(self, caplog):
        caplog.set_level(logging.INFO)

        _server(StubStore(events=3))._purge_events_once()

        assert _purge_lines(caplog) == ["purge: deleted_events=3"]

    def test_an_interval_below_one_deletes_nothing_and_says_why(self, caplog):
        store = StubStore(interval=0)

        _server(store)._purge_once()

        assert store.sweeps == 0
        assert _purge_lines(caplog) == [
            "purge skipped: setting 'purge_interval_minutes' must be at least 1",
        ]

    def test_a_bad_event_setting_is_reported(self, tmp_data_dir, caplog):
        store = storage.SqliteMessageStore.open(tmp_data_dir / "interagents.sqlite3")
        with store.connection:
            store.connection.execute(
                "update settings set value = 'x' where key = 'events_retention_days'")
        try:
            _server(store)._purge_events_once()
        finally:
            store.close()

        assert _purge_lines(caplog) == [
            "event purge skipped: setting 'events_retention_days' is not an integer",
        ]

    @pytest.mark.parametrize("call, line", [
        ("_purge_once", "purge failed, will retry: OperationalError"),
        ("_purge_events_once", "event purge failed, will retry: OperationalError"),
    ])
    def test_a_failing_sweep_is_logged_without_its_message(self, caplog, call, line):
        server = _server(StubStore(error=sqlite3.OperationalError("secret detail")))

        getattr(server, call)()

        assert _purge_lines(caplog) == [line]


class TestTask:
    async def test_it_keeps_sweeping_after_a_failure(self, monkeypatch):
        monkeypatch.setattr(retention, "next_pause_seconds", lambda store: FAST)
        store = StubStore(error=sqlite3.OperationalError("locked"))
        task = asyncio.create_task(_server(store)._purge_loop())
        try:
            await _until(lambda: store.sweeps >= 2 and store.event_sweeps >= 2)
        finally:
            task.cancel()
            await task

    async def test_it_waits_before_the_first_sweep(self, monkeypatch):
        waiting = asyncio.Event()

        async def never(seconds):
            waiting.set()
            await asyncio.Future()

        store = StubStore()
        monkeypatch.setattr(asyncio, "sleep", never)
        task = asyncio.create_task(_server(store)._purge_loop())
        await asyncio.wait_for(waiting.wait(), timeout=2.0)
        task.cancel()
        await task

        assert (store.sweeps, store.event_sweeps) == (0, 0)

    async def test_without_a_store_there_is_no_task_work(self):
        await asyncio.wait_for(_server(None)._purge_loop(), timeout=2.0)

    async def test_a_running_server_removes_old_history(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        monkeypatch.setattr(retention, "next_pause_seconds", lambda store: FAST)
        shared.secure_dir(tmp_data_dir)
        seeded = storage.SqliteMessageStore.open()
        seeded.store_message(
            message_id="ancient", kind="direct", from_session_id="s", from_name="milk",
            from_agent="claude", text="body", created_at=LONG_AGO, recipients=["r"],
            to_name="luffy",
        )
        seeded.close()
        server = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
        task = asyncio.create_task(server.serve())
        await server.wait_ready()
        reader = sqlite3.connect(storage.db_path())
        try:
            await _until(lambda: reader.execute("select count(*) from messages").fetchone()[0] == 0)
        finally:
            reader.close()
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)

    async def test_the_ignored_env_var_is_announced(self, monkeypatch, caplog):
        monkeypatch.setenv("INTERAGENTS_RETENTION_DAYS", "0")

        _server(None)

        assert _purge_lines(caplog) == []
        assert any("INTERAGENTS_RETENTION_DAYS is no longer read" in r.getMessage()
                   for r in caplog.records)
