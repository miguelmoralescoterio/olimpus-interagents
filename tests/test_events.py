"""What happened on the bus stays on record, without ever quoting a message."""

from __future__ import annotations

import json
import os
import runpy
import sqlite3
import sys
from pathlib import Path

import pytest

from bin import bootstrap, eventschema, events, recorder, shared, storage
from bin.failure_trace import FileFailureTrace
from bin.ports import EventRecord, LifecycleEvent, LostEvents
from tests.test_ack_and_zombies import _agent, _next, _settle
from tests.test_agent_identity import buses  # noqa: F401  (fixture)

SECRET = "ghp_ThisBodyMustNeverReachTheEventLog"
AT = [f"2026-12-01T10:0{i}:00+00:00" for i in range(10)]
SID = "11111111-2222-3333-4444-555555555555"
COLUMNS = [
    "id", "at", "kind", "agent", "session_id", "message_id", "count", "code", "detail", "cutoff",
]
FIELDS = {
    "agent": "luffy", "session_id": SID, "message_id": "ab12cd34", "count": 2,
    "detail": "messages=2,inbox=0", "cutoff": "2026-10-01T00:00:00+00:00",
}


@pytest.fixture
def store(tmp_data_dir):
    opened = bootstrap.open_store()
    yield opened
    opened.close()


def _event(kind="server_started", at=AT[0], **fields):
    return EventRecord(kind=kind, at=at, **fields)


def _rows(connection):
    return [dict(r) for r in connection.execute("select * from events order by id")]


def _kinds(connection):
    return [r["kind"] for r in _rows(connection)]


class TestWhatAnEventMaySay:
    def test_the_table_has_no_column_for_free_text(self, store):
        columns = [r["name"] for r in store.connection.execute("pragma table_info(events)")]

        assert columns == COLUMNS

    @pytest.mark.parametrize("kind", sorted(eventschema.KINDS))
    def test_every_kind_is_accepted_with_what_it_requires(self, store, kind):
        required, codes = eventschema.KINDS[kind]
        fields = {name: FIELDS[name] for name in required if name != "code"}
        if codes:
            fields["code"] = sorted(codes)[0]

        store.record_event(_event(kind, **fields))

        assert _kinds(store.connection) == [kind]

    @pytest.mark.parametrize("kind, fields, complaint", [
        ("made_up", {}, "unknown kind"),
        ("message_queued", {"agent": "luffy"}, "message_queued needs message_id"),
        ("pulses_expired", {}, "pulses_expired needs count"),
        ("server_started", {"agent": SECRET}, "agent is not an identifier"),
        ("server_started", {"session_id": "a b"}, "session_id is not an identifier"),
        ("server_started", {"message_id": SECRET}, "message_id is not an identifier"),
        ("server_started", {"code": "stopped"}, "code is not one of the codes"),
        ("agent_left", {"agent": "luffy", "session_id": SID, "code": SECRET},
         "code is not one of the codes"),
        ("server_started", {"count": -1}, "count must be"),
        ("server_started", {"count": SECRET}, "count must be"),
        ("purge_deleted", {"cutoff": "2026-10-01"}, "purge_deleted needs detail"),
        ("purge_deleted", {"detail": "inbox=1"}, "purge_deleted needs cutoff"),
        ("history_purge", {}, "history_purge needs code"),
        ("history_purge", {"code": "ok", "detail": SECRET}, "detail is not an identifier"),
        ("history_purge", {"code": "ok", "detail": "secrets=1"}, "detail is not an identifier"),
        ("history_purge", {"code": "ok", "cutoff": SECRET}, "cutoff is not an identifier"),
    ])
    def test_a_badly_formed_event_is_refused_without_echoing_it(
        self, store, kind, fields, complaint,
    ):
        with pytest.raises(eventschema.InvalidEvent) as refused:
            store.record_event(_event(kind, **fields))

        assert complaint in str(refused.value)
        assert SECRET not in str(refused.value)
        assert _rows(store.connection) == []


class TestMigration:
    def test_an_existing_database_gains_the_table_and_keeps_its_rows(self, tmp_data_dir):
        first = bootstrap.open_store()
        first.connection.execute("drop table events")
        first.agent_joined(name="luffy", label="claude", session_id=SID, at=AT[0])
        first.close()

        again = bootstrap.open_store()
        try:
            again.record_event(_event())
            agents = again.connection.execute("select count(*) from agents").fetchone()[0]
            assert (_kinds(again.connection), agents) == (["server_started"], 1)
        finally:
            again.close()

    def test_opening_twice_keeps_what_was_recorded(self, tmp_data_dir):
        for at in AT[:2]:
            opened = bootstrap.open_store()
            opened.record_event(_event(at=at))
            opened.close()

        final = bootstrap.open_store()
        try:
            assert [r["at"] for r in _rows(final.connection)] == AT[:2]
        finally:
            final.close()


class TestRecordingFailures:
    def test_a_write_that_fails_is_counted_outside_the_database(self, tmp_data_dir, caplog):
        class Broken:
            def record_event(self, event):
                raise sqlite3.OperationalError(f"disk full while writing {SECRET}")

        events_log = bootstrap.open_event_recorder(Broken())

        events_log.record("server_started")
        events_log.record("server_stopped")

        trace = bootstrap.open_failure_trace().path
        assert _losses() == (2, "OperationalError")
        assert SECRET not in trace.read_text() + caplog.text
        assert "event server_stopped not recorded: OperationalError" in caplog.text

    def test_a_missing_store_counts_as_a_loss(self, tmp_data_dir):
        bootstrap.open_event_recorder(None).record("server_started")

        assert _losses() == (1, "StoreUnavailable")

    def test_persistence_turned_off_on_purpose_is_not_a_loss(self, tmp_data_dir, monkeypatch):
        monkeypatch.setenv(storage.SQLITE_ENABLED_ENV, "0")

        bootstrap.open_event_recorder(None).record("server_started")

        assert bootstrap.open_failure_trace().read() is None

    def test_a_badly_formed_event_is_counted_not_stored(self, store):
        bootstrap.open_event_recorder(store).record("made_up")

        assert (_losses(), _rows(store.connection)) == ((1, "InvalidEvent"), [])

    @pytest.mark.parametrize("content", [b"not json", b"[1]", b'{"count": 1}', b"\xff\xfe"])
    def test_an_unreadable_trace_is_an_unknown_loss_and_stays_unknown(self, tmp_path, content):
        trace = FileFailureTrace(tmp_path / "events.failures.json")
        trace.path.write_bytes(content)
        before = trace.read()

        trace.note(error="OperationalError", at=AT[1])

        assert before is not None and before.count is None
        assert trace.read() == LostEvents(count=None, last_at=AT[1], last_error="OperationalError")

    def test_a_trace_that_cannot_be_opened_is_reported(self, tmp_path):
        path = tmp_path / "events.failures.json"
        path.mkdir()

        lost = FileFailureTrace(path).read()

        assert (lost.count, lost.last_error) == (None, "IsADirectoryError")

    def test_a_trace_that_cannot_be_written_warns_and_does_not_raise(self, tmp_path, caplog):
        path = tmp_path / "events.failures.json"
        path.mkdir()

        FileFailureTrace(path).note(error="OperationalError", at=AT[0])

        assert "lost event could not be counted" in caplog.text

    @pytest.mark.parametrize("kind, expected", [
        ("connected", "agent_connected"),
        ("reconnected", "agent_reconnected"),
    ])
    def test_lifecycle_changes_become_events(self, store, kind, expected):
        events_log = bootstrap.open_event_recorder(store)
        for observer in bootstrap.lifecycle_observers(events_log):
            observer.on_lifecycle(LifecycleEvent(kind, "luffy", SID, AT[0]))

        assert [(r["kind"], r["agent"], r["session_id"]) for r in _rows(store.connection)] == [
            (expected, "luffy", SID),
        ]


def _losses():
    lost = bootstrap.open_failure_trace().read()
    return lost and (lost.count, lost.last_error)


def _seed(count):
    seeded = bootstrap.open_store()
    for at in AT[:count]:
        seeded.record_event(_event(at=at))
    seeded.close()


def _run(capsys, *argv):
    code = events.main(list(argv))
    out, err = capsys.readouterr()
    return code, [line.split()[0] for line in out.splitlines()[1:]], err


class TestReading:
    def test_everything_fits_oldest_first_and_says_nothing_else(self, tmp_data_dir, capsys):
        _seed(3)

        assert _run(capsys, "--limit", "3") == (0, AT[:3], "")

    def test_a_cut_by_limit_is_pagination_not_an_incomplete_answer(self, tmp_data_dir, capsys):
        _seed(4)

        code, shown, err = _run(capsys, "--limit", "3")

        assert (code, shown) == (0, AT[1:4])
        assert "mostrando 3; hay más" in err
        assert "INCOMPLETO" not in err

    def test_a_lost_event_inside_the_window_is_an_incomplete_answer(self, tmp_data_dir, capsys):
        _seed(3)
        bootstrap.open_failure_trace().note(error="OperationalError", at=AT[5])

        code, shown, err = _run(capsys)

        assert (code, shown) == (events.EXIT_INCOMPLETE, AT[:3])
        assert f"INCOMPLETO: 1 eventos no se pudieron escribir (último {AT[5]}" in err

    @pytest.mark.parametrize("limit, expected", [("2", 0), ("3", events.EXIT_INCOMPLETE)])
    def test_a_loss_older_than_what_was_asked_for_does_not_count(
        self, tmp_data_dir, capsys, limit, expected,
    ):
        _seed(4)
        bootstrap.open_failure_trace().note(error="OperationalError", at=AT[1])

        code, _, _ = _run(capsys, "--limit", limit)

        assert code == expected

    def test_a_loss_before_the_whole_history_still_counts(self, tmp_data_dir, capsys):
        _seed(4)
        bootstrap.open_failure_trace().note(error="OperationalError", at="2026-11-30T00:00:00+00:00")

        code, _, _ = _run(capsys)

        assert code == events.EXIT_INCOMPLETE

    def test_an_unreadable_trace_makes_the_answer_incomplete(self, tmp_data_dir, capsys):
        _seed(4)
        bootstrap.open_failure_trace().path.write_text("not json")

        code, _, err = _run(capsys, "--limit", "1")

        assert code == events.EXIT_INCOMPLETE
        assert "un número desconocido de eventos" in err

    def test_losses_with_no_database_are_still_reported_and_none_is_created(
        self, tmp_data_dir, capsys,
    ):
        bootstrap.open_failure_trace().note(error="StoreUnavailable", at=AT[0])

        code, shown, _ = _run(capsys)

        assert (code, shown, storage.db_path().exists()) == (events.EXIT_INCOMPLETE, [], False)

    def test_persistence_off_is_said_out_loud(self, tmp_data_dir, capsys, monkeypatch):
        monkeypatch.setenv(storage.SQLITE_ENABLED_ENV, "0")

        code, shown, err = _run(capsys)

        assert (code, shown) == (0, [])
        assert "persistencia desactivada" in err

    def test_a_database_that_cannot_be_read_is_an_error_not_an_empty_list(
        self, tmp_data_dir, capsys,
    ):
        shared.secure_dir(tmp_data_dir)
        storage.db_path().write_text("this is not a database " * 100)

        code, shown, err = _run(capsys)

        assert (code, shown, err) == (1, [], "events unavailable: DatabaseError\n")

    @pytest.mark.parametrize("limit", ["0", "1001"])
    def test_a_limit_out_of_range_is_refused(self, tmp_data_dir, capsys, limit):
        with pytest.raises(SystemExit) as refused:
            events.main(["--limit", limit])

        assert refused.value.code == 2


class TestServerEvents:
    async def test_a_whole_exchange_is_recorded_without_any_message_text(self, buses):
        srv, port, token = await buses()
        sender, sender_sid, _ = await _agent(port, token, "luffy")
        receiver, receiver_sid, _ = await _agent(port, token, "milk")
        await receiver.close()
        await _settle(lambda: receiver_sid not in srv._registry)

        await sender.send(json.dumps({"op": "send", "to": "milk", "text": SECRET}))
        queued = await _next(sender, "queued")
        await sender.close()
        await _settle(lambda: not srv._registry)
        again, again_sid, _ = await _agent(port, token, "milk")
        await again.close()
        await buses.stop(srv)

        stored = bootstrap.open_store()
        try:
            rows = _rows(stored.connection)
        finally:
            stored.close()
        assert [(r["kind"], r["agent"], r["code"]) for r in rows] == [
            ("server_started", "", ""),
            ("agent_connected", "luffy", ""),
            ("agent_connected", "milk", ""),
            ("agent_left", "milk", "dropped"),
            ("message_queued", "milk", ""),
            ("agent_left", "luffy", "dropped"),
            ("agent_reconnected", "milk", ""),
            ("agent_left", "milk", "dropped"),
            ("server_stopped", "", ""),
        ]
        assert rows[4]["message_id"] == queued["msg_id"]
        assert SECRET not in json.dumps(rows)

    async def test_a_message_neither_stored_nor_pushed_is_on_record(self, buses, monkeypatch):
        srv, port, token = await buses()
        sender, _, _ = await _agent(port, token, "luffy")
        receiver, _, _ = await _agent(port, token, "milk")

        async def refuse(target, msg):
            return False

        def fail(**kwargs):
            raise sqlite3.OperationalError("disk full")

        monkeypatch.setattr(srv, "_safe_send", refuse)
        monkeypatch.setattr(srv._store, "store_message", fail)

        await sender.send(json.dumps({"op": "send", "to": "milk", "text": SECRET}))
        error = await _next(sender, "accepted")

        rows = [r for r in _rows(srv._store.connection) if r["message_id"]]
        assert error["code"] == shared.ErrorCode.DELIVERY_FAILED
        assert [(r["kind"], r["agent"], r["code"]) for r in rows] == [
            ("persist_failed", "milk", "direct"),
            ("delivery_failed", "milk", ""),
        ]
        await sender.close()
        await receiver.close()

    async def test_expired_pulses_are_counted(self, buses, monkeypatch):
        srv, _, _ = await buses()
        monkeypatch.setattr(srv._store, "expire_undelivered", lambda **kwargs: ["a1", "b2"])

        srv._expire_undelivered()

        last = _rows(srv._store.connection)[-1]
        assert (last["kind"], last["count"]) == ("pulses_expired", 2)

    async def test_a_server_whose_event_writes_fail_keeps_serving_and_says_so(
        self, buses, monkeypatch, capsys,
    ):
        def fail(self, event):
            raise sqlite3.OperationalError("disk full")

        monkeypatch.setattr(storage.SqliteMessageStore, "record_event", fail)
        srv, port, token = await buses()

        ws, _, welcome = await _agent(port, token, "luffy")
        await ws.close()
        await buses.stop(srv)
        code, shown, _ = _run(capsys)

        assert welcome["op"] == "welcome"
        assert (code, shown) == (events.EXIT_INCOMPLETE, [])
        assert bootstrap.open_failure_trace().read().count == 4


class TestRunAsAScript:
    def test_the_exit_code_reaches_the_shell(self, tmp_data_dir, monkeypatch, capsys):
        skill_dir = str(Path(events.__file__).resolve().parent.parent)
        monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
        monkeypatch.setattr(sys, "path", [p for p in sys.path if p != skill_dir])
        monkeypatch.setattr(sys, "argv", ["events.py"])
        bootstrap.open_failure_trace().note(error="StoreUnavailable", at=AT[0])

        with pytest.raises(SystemExit) as done:
            runpy.run_path(events.__file__, run_name="__main__")

        assert (done.value.code, skill_dir in sys.path) == (events.EXIT_INCOMPLETE, True)

    def test_it_runs_under_the_project_venv_when_there_is_one(self, tmp_path, monkeypatch):
        venv_python = tmp_path / ".olimpus" / "interagents" / "venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.touch()
        replaced = []
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("INTERAGENTS_NO_REEXEC", raising=False)
        monkeypatch.setattr(os, "execv", lambda path, argv: replaced.append((path, argv)))
        monkeypatch.setattr(sys, "argv", ["events.py", "--limit", "5"])

        runpy.run_path(events.__file__, run_name="imported")

        assert replaced == [
            (str(venv_python), [str(venv_python), events.__file__, "--limit", "5"]),
        ]
