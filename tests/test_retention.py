"""Retention of old history: what a sweep removes, what it keeps, and how much
it removes at a time. Every database here lives in a temporary directory."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from bin import ports, retention, storage
from bin.ports import PurgeReport, RetentionConfigError, RetentionSettings

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
RETENTION_DAYS = 60
ROOMY = 1000


def _ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


OLD = _ago(61)
RECENT = _ago(59)


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(storage, "_utcnow", lambda: NOW)


@pytest.fixture
def store(tmp_data_dir):
    opened = storage.SqliteMessageStore.open(tmp_data_dir / "interagents.sqlite3")
    yield opened
    opened.close()


def _message(store, message_id, *, at=OLD, recipients=("rcpt",), to_name="",
             kind="broadcast", sender="sender"):
    store.store_message(
        message_id=message_id, kind=kind, from_session_id=sender, from_name="milk",
        from_agent="claude", text="body", created_at=at, recipients=list(recipients),
        to_name=to_name,
    )


def _direct(store, message_id, **kwargs):
    _message(store, message_id, kind="direct", to_name="luffy", **kwargs)


def _session(store, session_id, *, seen=OLD, active=False):
    store.upsert_session(
        session_id=session_id, name=session_id, label="claude", cwd="/tmp", pid=1,
        connected_at=seen, last_seen_at=seen,
    )
    if not active:
        store.mark_session_disconnected(session_id=session_id, disconnected_at=seen)


def _column(store, sql, *params):
    return [row[0] for row in store.connection.execute(sql, params)]


def _messages(store):
    return _column(store, "select id from messages order by id")


def _sessions(store):
    return _column(store, "select id from sessions order by id")


def _rows(store):
    return {
        table: _column(store, f"select count(*) from {table}")[0]
        for table in ("messages", "message_deliveries", "inbox", "sessions")
    }


def _event(store, at):
    store.record_event(ports.EventRecord(at=at, kind="server_started"))


def _events(store):
    # The trail a purge leaves of itself is covered in test_purge_audit.
    return _column(store, "select at from events where kind != 'purge_deleted' order by at")


def _total(store):
    return sum(_rows(store).values())


def _set(store, key, value):
    with store.connection:
        store.connection.execute("update settings set value = ? where key = ?", (value, key))


def _drain(store, limit):
    reports = []
    while True:
        before = _total(store)
        report = store.purge_older_than(RETENTION_DAYS, limit)
        reports.append(report)
        assert before - _total(store) == report.deleted, "reported rows differ from removed rows"
        assert report.deleted <= limit, "batch exceeded the limit"
        if report.remaining == 0:
            return reports
        assert report.deleted > 0, "sweep stalled with rows still eligible"


class TestSettings:
    def test_a_new_database_holds_the_defaults(self, store):
        stored = dict(store.connection.execute("select key, value from settings").fetchall())

        assert stored == {
            "retention_days": "60", "purge_batch_limit": "5000",
            "purge_interval_minutes": "30", "events_retention_days": "180",
        }
        assert store.retention_settings() == RetentionSettings(days=60, batch_limit=5000)

    def test_reopening_keeps_the_values_somebody_changed(self, tmp_data_dir):
        path = tmp_data_dir / "interagents.sqlite3"
        first = storage.SqliteMessageStore.open(path)
        _set(first, "retention_days", "7")
        first.close()

        second = storage.SqliteMessageStore.open(path)
        try:
            assert second.retention_settings() == RetentionSettings(days=7, batch_limit=5000)
        finally:
            second.close()

    def test_an_up_to_date_database_is_not_written_on_open(self, store):
        statements: list[str] = []
        store.connection.set_trace_callback(statements.append)

        storage.ensure_settings(store.connection)

        assert any("select key from settings" in statement for statement in statements)
        assert not any("insert" in statement.lower() for statement in statements)

    def test_the_schema_stays_on_the_same_user_version(self, store):
        assert _column(store, "pragma user_version") == [storage.SCHEMA_VERSION]

    def test_a_removed_row_falls_back_to_the_default(self, store):
        with store.connection:
            store.connection.execute("delete from settings")

        assert store.retention_settings() == RetentionSettings(days=60, batch_limit=5000)

    @pytest.mark.parametrize("key", ["retention_days", "purge_batch_limit"])
    @pytest.mark.parametrize("raw", ["off", "", "30.5", None])
    def test_a_value_that_is_not_an_integer_deletes_nothing_and_says_why(self, store, key, raw):
        _message(store, "m1")
        _set(store, key, raw)

        with pytest.raises(RetentionConfigError) as error:
            retention.sweep(store)

        assert str(error.value) == f"setting '{key}' is not an integer"
        assert _messages(store) == ["m1"]

    def test_surrounding_spaces_are_accepted(self, store):
        _set(store, "retention_days", " 30 ")

        assert store.retention_settings().days == 30

    def test_each_sweep_reads_the_current_values(self, store):
        _message(store, "m1", at=_ago(40))

        untouched = retention.sweep(store)
        _set(store, "retention_days", "30")
        purged = retention.sweep(store)

        assert untouched.deleted == 0
        assert _messages(store) == []
        assert purged.deleted == 2

    def test_the_batch_limit_setting_bounds_the_sweep(self, store):
        for index in range(4):
            _message(store, f"m{index}")
        _set(store, "purge_batch_limit", "4")

        report = retention.sweep(store)

        assert (report.deleted, report.remaining) == (4, 4)


class TestWhatIsOld:
    def test_only_history_older_than_the_window_is_removed(self, store):
        _direct(store, "old", at=OLD)
        _direct(store, "recent", at=RECENT)

        report = store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert _messages(store) == ["recent"]
        assert _column(store, "select message_id from message_deliveries") == ["recent"]
        assert _column(store, "select message_id from inbox") == ["recent"]
        assert (report.deleted, report.remaining) == (3, 0)

    def test_a_message_exactly_at_the_cutoff_is_kept(self, store):
        _message(store, "edge", at=_ago(RETENTION_DAYS))

        assert store.purge_older_than(RETENTION_DAYS, ROOMY).deleted == 0
        assert _messages(store) == ["edge"]

    @pytest.mark.parametrize("days", [0, -1])
    def test_zero_or_negative_days_disables_retention(self, store, days):
        _direct(store, "ancient", at=_ago(4000))
        _session(store, "gone", seen=_ago(4000))
        before = _rows(store)

        report = store.purge_older_than(days, ROOMY)

        assert report == PurgeReport()
        assert _rows(store) == before

    def test_the_disabled_setting_deletes_nothing_through_the_use_case(self, store):
        _direct(store, "ancient", at=_ago(4000))
        _set(store, "retention_days", "0")
        before = _rows(store)

        assert retention.sweep(store) == PurgeReport()
        assert _rows(store) == before


class TestBatches:
    @pytest.mark.parametrize("limit", [-1, 0, 1])
    def test_a_limit_too_small_to_make_progress_is_rejected(self, store, limit):
        _message(store, "m1")

        with pytest.raises(RetentionConfigError) as error:
            store.purge_older_than(RETENTION_DAYS, limit)

        assert str(error.value) == "purge batch limit must be at least 2"
        assert _messages(store) == ["m1"]

    def test_oldest_messages_go_first_and_the_rest_is_reported(self, store):
        _message(store, "newer", at=_ago(70))
        _message(store, "oldest", at=_ago(90))

        report = store.purge_older_than(RETENTION_DAYS, 2)

        assert _messages(store) == ["newer"]
        assert (report.deleted, report.remaining) == (2, 2)

    @pytest.mark.parametrize("limit", [2, 3, 4, 7])
    @pytest.mark.parametrize("make", [_message, _direct])
    def test_a_wide_message_is_removed_across_batches_within_the_limit(self, store, limit, make):
        make(store, "wide", recipients=[f"r{index}" for index in range(9)])
        _direct(store, "keep", at=RECENT)

        reports = _drain(store, limit)

        assert _messages(store) == ["keep"]
        assert _column(store, "select message_id from message_deliveries") == ["keep"]
        assert sum(report.purged_undelivered for report in reports) == 1

    def test_the_budget_left_by_one_message_is_not_exceeded_by_the_next(self, store):
        _message(store, "a", at=_ago(90))
        _message(store, "b", at=_ago(80), recipients=["r1", "r2", "r3"])

        report = store.purge_older_than(RETENTION_DAYS, 4)

        assert report.deleted == 4
        assert _messages(store) == ["b"]
        assert report.remaining == 2

    def test_a_message_that_does_not_fit_is_not_skipped_for_a_newer_one(self, store):
        _message(store, "wide", at=_ago(90), recipients=["r1", "r2", "r3"])
        _message(store, "small", at=_ago(80), recipients=[])

        report = store.purge_older_than(RETENTION_DAYS, 3)

        assert _messages(store) == ["small", "wide"]
        assert report.deleted == 2

    def test_a_failure_midway_removes_nothing(self, store):
        _direct(store, "m1")
        store.connection.execute(
            "create trigger refuse before delete on messages "
            "begin select raise(abort, 'refused'); end"
        )
        before = _rows(store)

        with pytest.raises(sqlite3.IntegrityError, match="refused"):
            store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert _rows(store) == before
        assert store.connection.in_transaction is False

    def test_the_sweep_reports_how_long_it_took(self, store, monkeypatch):
        ticks = iter([10.0, 10.25])
        monkeypatch.setattr(storage.time, "monotonic", lambda: next(ticks))

        assert store.purge_older_than(RETENTION_DAYS, ROOMY).took_ms == 250


def _receive(store, message_id, session_id, mark):
    if mark == "delivered":
        store.mark_delivered(message_id=message_id, session_id=session_id, delivered_at=OLD)
    elif mark == "read":
        store.mark_read(message_id=message_id, session_id=session_id, read_at=OLD)


def _counters(reports):
    return (
        sum(report.purged_undelivered for report in reports),
        sum(report.purged_unread for report in reports),
    )


class TestUnreadEvidence:
    @pytest.mark.parametrize("mark, undelivered_and_unread", [
        (None, (1, 0)), ("delivered", (0, 1)), ("read", (0, 0)),
    ])
    @pytest.mark.parametrize("make", [_message, _direct])
    def test_never_delivered_and_delivered_unread_are_counted_apart(
        self, store, make, mark, undelivered_and_unread,
    ):
        make(store, "m1")
        _receive(store, "m1", "rcpt", mark)

        report = store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert _counters([report]) == undelivered_and_unread
        assert _messages(store) == []

    def test_a_reply_without_read_state_still_counts_as_read(self, store):
        _message(store, "m1")
        with store.connection:
            store.connection.execute("update message_deliveries set read_at = ?", (OLD,))

        assert _counters([store.purge_older_than(RETENTION_DAYS, ROOMY)]) == (0, 0)

    def test_an_inbox_receipt_counts_even_after_its_delivery_is_gone(self, store):
        _direct(store, "m1")
        store.ack_delivery(message_id="m1", session_id="rcpt", acked_at=OLD)
        with store.connection:
            store.connection.execute("delete from message_deliveries")

        assert _counters([store.purge_older_than(RETENTION_DAYS, ROOMY)]) == (0, 1)

    def test_an_inbox_receipt_survives_the_split_when_no_delivery_proves_it(self, store):
        _direct(store, "wide", recipients=[f"r{index}" for index in range(5)])
        with store.connection:
            store.connection.execute("update inbox set delivered_at = ?", (OLD,))

        reports = _drain(store, 2)

        assert len(reports) > 1
        assert _counters(reports) == (0, 1)

    @pytest.mark.parametrize("limit", [2, 3, 5])
    @pytest.mark.parametrize("marks, expected", [
        ({"r3": "delivered"}, (0, 1)),
        ({"r3": "read"}, (0, 0)),
        ({"r0": "delivered", "r1": "read", "r2": "delivered"}, (0, 0)),
        ({}, (1, 0)),
    ])
    @pytest.mark.parametrize("make", [_message, _direct])
    def test_splitting_a_message_does_not_change_how_it_is_counted(
        self, store, make, marks, expected, limit,
    ):
        make(store, "wide", recipients=[f"r{index}" for index in range(6)])
        for session_id, mark in marks.items():
            _receive(store, "wide", session_id, mark)

        reports = _drain(store, limit)

        assert len(reports) > 1
        assert _counters(reports) == expected


class TestOldSessions:
    def test_old_closed_sessions_nothing_refers_to_are_removed(self, store):
        _session(store, "orphan")
        _session(store, "fresh", seen=RECENT)
        _session(store, "alive", active=True)

        report = store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert _sessions(store) == ["alive", "fresh"]
        assert (report.deleted, report.remaining) == (1, 0)

    @pytest.mark.parametrize("reference", ["sender", "addressee", "recipient"])
    def test_a_session_with_a_living_message_is_kept(self, store, reference):
        _session(store, "kept")
        store.store_message(
            message_id="live", kind="direct",
            from_session_id="kept" if reference == "sender" else "x",
            from_name="milk", from_agent="claude", text="body", created_at=RECENT,
            recipients=["kept"] if reference == "recipient" else [],
            to_session_id="kept" if reference == "addressee" else "",
        )

        store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert _sessions(store) == ["kept"]

    def test_sessions_share_the_batch_limit_with_messages(self, store):
        _message(store, "m1")
        _session(store, "s1")
        _session(store, "s2")

        first = store.purge_older_than(RETENTION_DAYS, 3)

        assert (first.deleted, first.remaining) == (3, 1)
        assert len(_sessions(store)) == 1


class TestLimitsOfTheSweep:
    def test_the_message_log_is_left_alone(self, store, tmp_data_dir):
        log = tmp_data_dir / "messages.log"
        log.write_text('{"msg_id": "m1"}\n', encoding="utf-8")
        _message(store, "m1")

        store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert log.read_text(encoding="utf-8") == '{"msg_id": "m1"}\n'

    def test_the_sweep_never_vacuums(self, store):
        statements: list[str] = []
        _message(store, "m1")
        store.connection.set_trace_callback(statements.append)

        store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert any("delete from" in statement for statement in statements)
        assert not any("vacuum" in statement.lower() for statement in statements)

    def test_the_report_is_immutable(self):
        with pytest.raises(AttributeError):
            ports.PurgeReport().deleted = 1


class TestRemaining:
    @pytest.mark.parametrize("messages, limit, remaining, capped", [
        (8, 4, 4, True),
        (5, 6, 4, False),
    ])
    def test_it_is_counted_no_further_than_the_batch_limit(
        self, store, messages, limit, remaining, capped,
    ):
        for index in range(messages):
            _message(store, f"m{index}")

        report = store.purge_older_than(RETENTION_DAYS, limit)

        assert (report.remaining, report.remaining_capped) == (remaining, capped)

    def test_the_cap_holds_across_every_kind_of_row(self, store):
        _direct(store, "m1", at=_ago(90))
        for index in range(3):
            _direct(store, f"n{index}", at=_ago(80))
        _session(store, "orphan")

        report = store.purge_older_than(RETENTION_DAYS, 3)

        assert (report.remaining, report.remaining_capped) == (3, True)

    def test_recent_rows_are_never_reported_as_remaining(self, store):
        _direct(store, "recent", at=RECENT)

        report = store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert (report.remaining, report.remaining_capped) == (0, False)

    def test_the_report_says_which_window_it_used(self, store):
        assert store.purge_older_than(RETENTION_DAYS, ROOMY).older_than_days == RETENTION_DAYS


class TestBatchSelectIsBounded:
    def test_a_sweep_never_loads_more_old_messages_than_its_limit(self, store):
        for index in range(8):
            _message(store, f"m{index}")
        statements: list[str] = []
        store.connection.set_trace_callback(statements.append)

        store.purge_older_than(RETENTION_DAYS, 3)

        batch = [s for s in statements if s.startswith("select id from messages where")]
        assert [s.rsplit(" ", 2)[-2:] for s in batch] == [["limit", "3"]]


class TestEventWindow:
    def test_purging_messages_leaves_the_events_alone(self, store):
        _message(store, "m1", at=_ago(4000))
        _event(store, _ago(4000))

        store.purge_older_than(RETENTION_DAYS, ROOMY)

        assert _events(store) == [_ago(4000)]
        assert _messages(store) == []

    def test_events_follow_their_own_window_and_not_the_message_one(self, store):
        _event(store, _ago(181))
        _event(store, _ago(179))
        _event(store, _ago(61))
        _message(store, "m1", at=_ago(4000))

        deleted = retention.sweep_events(store)

        assert deleted == 1
        assert _events(store) == [_ago(179), _ago(61)]
        assert _messages(store) == ["m1"]

    def test_the_event_window_is_configurable(self, store):
        _event(store, _ago(31))
        _event(store, _ago(29))
        _set(store, "events_retention_days", "30")

        assert retention.sweep_events(store) == 1
        assert _events(store) == [_ago(29)]

    @pytest.mark.parametrize("days", ["0", "-5"])
    def test_zero_or_negative_days_keeps_every_event(self, store, days):
        _event(store, _ago(4000))
        _set(store, "events_retention_days", days)

        assert retention.sweep_events(store) == 0
        assert _events(store) == [_ago(4000)]

    def test_events_leave_one_batch_at_a_time(self, store):
        for index in range(5):
            _event(store, _ago(200 + index))
        _set(store, "purge_batch_limit", "2")

        assert retention.sweep_events(store) == 2
        assert len(_events(store)) == 3

    def test_a_limit_below_one_removes_no_event(self, store):
        _event(store, _ago(200))

        with pytest.raises(RetentionConfigError, match="at least 1"):
            store.purge_events_older_than(180, 0)

        assert _events(store) == [_ago(200)]
