"""Manual maintenance: VACUUM with its snapshot rotation and the by-hand purge of
never-received deliveries. Every database here lives in a temporary directory."""

from __future__ import annotations

import runpy
import socket
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone

import pytest

from bin import bootstrap, compaction, interagents, maintenance, retention, storage
from bin.ports import SnapshotError

OCTOBER = "2026-10-15T00:00:00+00:00"
SINCE, BEFORE = "2026-10-01", "2026-11-01"
PLENTY = 10 ** 12


@pytest.fixture
def store(tmp_data_dir):
    opened = storage.SqliteMessageStore.open()
    yield opened
    opened.close()


def _message(store, message_id, *, at=OCTOBER, recipients=("r1",), text="body"):
    store.store_message(
        message_id=message_id, kind="direct", from_session_id="s", from_name="milk",
        from_agent="claude", text=text, created_at=at, recipients=list(recipients),
        to_name="luffy",
    )


def _count(table):
    reader = sqlite3.connect(storage.db_path())
    try:
        return reader.execute(f"select count(*) from {table}").fetchone()[0]
    finally:
        reader.close()


def _deliveries():
    reader = sqlite3.connect(storage.db_path())
    try:
        return sorted(reader.execute("select message_id, session_id from message_deliveries"))
    finally:
        reader.close()


def _compact(store, snapshots=None, free=PLENTY):
    return compaction.compact(
        store, snapshots or bootstrap.open_snapshots(), free_bytes=free,
        stamp_before="20261203T000001", stamp_after="20261203T000002",
    )


def _bloat(store):
    for index in range(50):
        _message(store, f"m{index}", text="x" * 20000)
    with store.connection:
        store.connection.execute("delete from messages")


class TestCompaction:
    def test_it_shrinks_the_database_and_keeps_only_the_new_snapshot(self, store):
        _bloat(store)
        snapshots = bootstrap.open_snapshots()
        for stamp in ("20261201T000000", "20261202T000000"):
            snapshots.verify(snapshots.take(stamp))

        report = _compact(store, snapshots)

        assert report.bytes_after < report.bytes_before
        assert snapshots.names() == ["20261203T000002.sqlite3"]
        assert snapshots.is_verified(report.snapshot)
        assert (report.snapshot, report.dropped) == ("20261203T000002.sqlite3", 3)

    def test_without_room_for_the_rewrite_nothing_is_touched(self, store):
        _bloat(store)
        snapshots = bootstrap.open_snapshots()
        snapshots.take("20261201T000000")
        size = store.size_bytes()

        with pytest.raises(compaction.CompactionError, match="not enough free disk"):
            _compact(store, snapshots, free=size * 2 - 1)

        assert snapshots.names() == ["20261201T000000.sqlite3"]
        assert store.size_bytes() == size

    @pytest.mark.parametrize("bad, when, shrunk", [
        ("20261203T000001", "before", False),
        ("20261203T000002", "after", True),
    ])
    def test_a_snapshot_that_does_not_verify_removes_none(
        self, store, bad, when, shrunk,
    ):
        _bloat(store)
        snapshots = bootstrap.open_snapshots()
        snapshots.take("20261201T000000")
        real = snapshots.verify
        snapshots.verify = lambda name: not name.startswith(bad) and real(name)
        size = store.size_bytes()

        with pytest.raises(compaction.CompactionError, match=f"taken {when} the VACUUM"):
            _compact(store, snapshots)

        assert "20261201T000000.sqlite3" in snapshots.names()
        assert (store.size_bytes() < size) is shrunk

    def test_no_sweep_ever_vacuums(self, store):
        _message(store, "m1", at="2020-01-01T00:00:00+00:00")
        statements: list[str] = []
        store.connection.set_trace_callback(statements.append)

        retention.sweep(store)
        retention.sweep_events(store)

        assert any("delete from" in s for s in statements)
        assert not any("vacuum" in s.lower() for s in statements)


class TestVacuumCommand:
    @staticmethod
    def _run(free_port, *extra):
        return maintenance.main(["vacuum", "--port", str(free_port), *extra])

    def test_without_yes_it_only_describes(self, store, free_port, capsys):
        _bloat(store)
        size = store.size_bytes()

        assert self._run(free_port) == 0

        assert f"dry run: database={size} bytes" in capsys.readouterr().out
        assert store.size_bytes() == size
        assert bootstrap.open_snapshots().names() == []

    def test_with_yes_it_compacts(self, store, free_port, capsys):
        _bloat(store)
        size = store.size_bytes()

        assert self._run(free_port, "--yes") == 0

        out = capsys.readouterr()
        assert out.out.startswith(f"vacuum: {size} -> ")
        assert out.err == ""
        assert store.size_bytes() < size
        assert len(bootstrap.open_snapshots().names()) == 1

    def test_it_refuses_while_the_bus_listens(self, store, free_port, capsys):
        _bloat(store)
        size = store.size_bytes()
        with socket.socket() as bus:
            bus.bind(("127.0.0.1", free_port))
            bus.listen()

            assert self._run(free_port, "--yes") == 1

        assert "the bus is running" in capsys.readouterr().err
        assert store.size_bytes() == size

    def test_a_server_that_appears_meanwhile_is_reported(
        self, store, free_port, capsys, monkeypatch,
    ):
        answers = iter([False, True])
        monkeypatch.setattr(maintenance, "_server_listening", lambda *a: next(answers))

        assert self._run(free_port, "--yes") == 0

        assert "a server started meanwhile" in capsys.readouterr().err

    @pytest.mark.parametrize("error, printed", [
        (compaction.CompactionError("no room"), "error: no room"),
        (SnapshotError("not written"), "error: not written"),
        (sqlite3.OperationalError("secret"), "error: VACUUM failed: OperationalError"),
    ])
    def test_a_failure_is_an_error_exit(
        self, store, free_port, capsys, monkeypatch, error, printed,
    ):
        def fail(*args, **kwargs):
            raise error

        monkeypatch.setattr(compaction, "compact", fail)

        assert self._run(free_port, "--yes") == 1
        assert capsys.readouterr().err.strip() == printed

    def test_without_a_database_it_creates_none(self, tmp_data_dir, capsys):
        assert maintenance.main(["vacuum"]) == 1

        assert "no database to maintain" in capsys.readouterr().err
        assert not storage.db_path().exists()

    def test_the_port_defaults_to_the_configured_one(self, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_PORT", "4321")

        assert maintenance._arguments(["vacuum"]).port == 4321


def _evidence(store):
    """One pending delivery and one of every kind that proves something happened."""
    sessions = ["pending", "delivered", "read", "replied", "stamped", "seen"]
    _message(store, "m1", recipients=sessions)
    changes = {
        "delivered": "delivery_state = 'delivered'",
        "read": "delivery_state = 'read'",
        "replied": "disposition = 'replied'",
        "stamped": "delivered_at = '2026-10-15'",
        "seen": "read_at = '2026-10-15'",
    }
    with store.connection:
        for session, change in changes.items():
            store.connection.execute(
                f"update message_deliveries set {change} where session_id = ?", (session,))
    return sorted(changes)


def _purge_pending(*extra, since=SINCE, before=BEFORE):
    return maintenance.main(["purge-pending", "--since", since, "--before", before, *extra])


class TestPurgePendingCommand:
    def test_without_yes_it_only_counts(self, store, capsys):
        _evidence(store)

        assert _purge_pending() == 0

        assert "dry run: 1 never-received deliveries" in capsys.readouterr().out
        assert _count("message_deliveries") == 6

    def test_only_deliveries_with_no_trace_of_reception_leave(self, store, capsys):
        kept = _evidence(store)

        assert _purge_pending("--yes") == 0

        assert "purge-pending: deleted=1" in capsys.readouterr().out
        assert _deliveries() == [("m1", session) for session in kept]
        assert (_count("messages"), _count("inbox")) == (1, 1)

    def test_a_message_that_loses_every_delivery_is_not_deleted(self, store):
        _message(store, "m1", recipients=["r1", "r2"])

        _purge_pending("--yes")

        assert _count("message_deliveries") == 0
        assert (_count("messages"), _count("inbox")) == (1, 1)

    @pytest.mark.parametrize("configured, batches", [("5000", [500, 500]), ("200", [200] * 4)])
    def test_a_batch_is_never_bigger_than_a_slice(
        self, store, monkeypatch, configured, batches,
    ):
        with store.connection:
            store.connection.execute(
                "update settings set value = ? where key = 'purge_batch_limit'", (configured,))
        remaining = [sum(batches)]
        limits: list[int] = []
        pauses: list[float] = []

        def fake(since, before, limit):
            limits.append(limit)
            deleted = min(limit, remaining[0])
            remaining[0] -= deleted
            return deleted

        monkeypatch.setattr(store, "purge_pending_deliveries", fake)
        monkeypatch.setattr(maintenance.time, "sleep", pauses.append)

        total = maintenance._delete_pending(store, SINCE, BEFORE)

        assert total == sum(batches)
        assert limits == [*batches, batches[-1]]
        assert pauses == [maintenance.BATCH_PAUSE_SECONDS] * len(batches)

    def test_only_messages_inside_the_range_are_affected(self, store):
        _message(store, "september", at="2026-09-30T23:59:59+00:00")
        _message(store, "first", at="2026-10-01T00:00:00+00:00")
        _message(store, "november", at="2026-11-01T00:00:00+00:00")

        _purge_pending("--yes")

        assert [row[0] for row in _deliveries()] == ["november", "september"]

    def test_it_works_through_every_batch(self, store, capsys):
        _message(store, "m1", recipients=[f"r{index}" for index in range(5)])
        with store.connection:
            store.connection.execute(
                "update settings set value = '2' where key = 'purge_batch_limit'")

        _purge_pending("--yes")

        assert "deleted=5" in capsys.readouterr().out
        assert _count("message_deliveries") == 0

    def test_a_batch_limit_below_one_stops_it(self, store, capsys):
        _message(store, "m1")
        with store.connection:
            store.connection.execute(
                "update settings set value = '0' where key = 'purge_batch_limit'")

        assert _purge_pending("--yes") == 1

        assert "purge-pending stopped: ValueError" in capsys.readouterr().err
        assert _count("message_deliveries") == 1

    @pytest.mark.parametrize("since, before", [
        ("2026-11-01", "2026-10-01"),
        ("2026-10-01", "2026-10-01"),
        ("2026-10-01", datetime.now(tz=timezone.utc).date().isoformat()),
    ])
    def test_a_range_that_is_empty_or_too_fresh_is_refused(self, store, since, before, capsys):
        _message(store, "m1")

        assert _purge_pending("--yes", since=since, before=before) == 1

        assert "need --since < --before" in capsys.readouterr().err
        assert _count("message_deliveries") == 1

    def test_a_range_ending_yesterday_is_accepted(self, store):
        yesterday = datetime.now(tz=timezone.utc).date() - timedelta(days=1)

        assert _purge_pending(before=yesterday.isoformat()) == 0

    def test_both_ends_of_the_range_are_required(self):
        with pytest.raises(SystemExit):
            maintenance.main(["purge-pending", "--before", BEFORE])

    def test_the_server_has_no_way_to_run_it(self):
        server_source = (maintenance.Path(maintenance.__file__).parent / "server.py").read_text()

        assert "pending_deliveries" not in server_source


class TestEntryPoints:
    def test_help_does_nothing(self, store, capsys):
        _message(store, "m1")

        with pytest.raises(SystemExit) as stopped:
            maintenance.main(["--help"])

        assert stopped.value.code == 0
        assert _count("message_deliveries") == 1

    def test_the_wrapper_forwards_every_argument(self, monkeypatch):
        calls = []
        monkeypatch.setattr(interagents, "_exec_script", lambda *a: calls.append(a) or 0)
        monkeypatch.setattr(sys, "argv", ["interagents", "maintenance", "vacuum", "--yes"])

        assert interagents.main() == 0

        assert calls == [("maintenance.py", ["vacuum", "--yes"])]

    def test_the_script_runs_on_its_own(self, tmp_data_dir, monkeypatch, capsys):
        monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
        monkeypatch.setattr(sys, "argv", [maintenance.__file__, "vacuum"])

        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(maintenance.__file__, run_name="__main__")

        assert stopped.value.code == 1
        assert "no database to maintain" in capsys.readouterr().err
