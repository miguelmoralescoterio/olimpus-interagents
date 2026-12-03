"""Database snapshots, against throwaway databases under the test data dir."""

from __future__ import annotations

import shutil
import sqlite3
from types import SimpleNamespace

import pytest

from bin import snapshots as snapshots_mod
from bin import storage
from bin.ports import SnapshotError

MESSAGE_ID = "only-in-the-wal"


def _message_ids(path):
    conn = sqlite3.connect(str(path))
    try:
        return [row[0] for row in conn.execute("select id from messages")]
    finally:
        conn.close()


@pytest.fixture
def live(tmp_data_dir):
    """A live database whose last message has not been checkpointed."""
    conn = storage.connect()
    conn.execute("pragma wal_autocheckpoint = 0")
    conn.commit()
    conn.execute("pragma wal_checkpoint(truncate)")
    storage.store_message(
        conn, message_id=MESSAGE_ID, kind="direct", from_session_id="a", from_name="a",
        from_agent=None, text="hello", created_at="2026-12-03T00:00:00+00:00",
        recipients=["b"], to_session_id="b",
    )
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def store(tmp_data_dir, tmp_path):
    return snapshots_mod.SqliteSnapshots(storage.db_path(), tmp_path / "backups")


class TestTake:
    def test_a_message_still_in_the_wal_is_in_the_snapshot(self, live, store, tmp_path):
        main_file_alone = tmp_path / "main-only.sqlite3"
        shutil.copyfile(storage.db_path(), main_file_alone)
        assert _message_ids(main_file_alone) == [], "precondition: the message is only in the WAL"

        name = store.take("s1")

        assert _message_ids(store.directory / name) == [MESSAGE_ID]

    def test_writers_are_held_off_while_the_files_are_copied(self, live, store, monkeypatch):
        outcomes = []
        real_clone = snapshots_mod._clone_file

        def clone_while_someone_writes(source, target):
            writer = sqlite3.connect(str(storage.db_path()), timeout=0, isolation_level=None)
            try:
                writer.execute("begin immediate")
                outcomes.append("wrote")
            except sqlite3.OperationalError:
                outcomes.append("locked out")
            finally:
                writer.close()
            real_clone(source, target)

        monkeypatch.setattr(snapshots_mod, "_clone_file", clone_while_someone_writes)

        store.take("s1")

        assert outcomes == ["locked out"] * 3

    def test_snapshots_are_private_and_listed_oldest_first(self, live, store):
        store.take("s2")
        store.take("s1")

        assert store.names() == ["s1.sqlite3", "s2.sqlite3"]
        assert (store.directory / "s1.sqlite3").stat().st_mode & 0o777 == 0o600
        assert store.directory.stat().st_mode & 0o777 == 0o700
        assert list(store.directory.glob("*.partial*")) == []

    def test_without_a_database_nothing_is_reported_as_written(self, store):
        with pytest.raises(SnapshotError, match="no database"):
            store.take("s1")

        assert store.names() == []

    def test_a_copy_that_writes_nothing_is_a_failure(self, live, store, monkeypatch):
        monkeypatch.setattr(snapshots_mod, "_clone_file", lambda source, target: None)

        with pytest.raises(SnapshotError, match="was not written"):
            store.take("s1")

        assert store.names() == []

    def test_leftovers_of_a_killed_pass_are_removed(self, live, store):
        store.directory.mkdir()
        for suffix in ("", "-wal", "-shm"):
            (store.directory / f"s0.sqlite3.partial{suffix}").write_bytes(b"half")

        store.take("s1")

        assert list(store.directory.glob("*.partial*")) == []

    def test_a_copy_that_breaks_midway_leaves_no_leftovers(self, live, store, monkeypatch):
        def copy_main_then_fail(source, target):
            if str(source).endswith("-wal"):
                raise OSError("disk full")
            shutil.copyfile(source, target)

        monkeypatch.setattr(snapshots_mod, "_clone_file", copy_main_then_fail)

        with pytest.raises(SnapshotError, match="OSError: disk full"):
            store.take("s1")

        assert list(store.directory.iterdir()) == []

    def test_where_cloning_is_unsupported_a_plain_copy_is_made(self, tmp_path, monkeypatch):
        source, target = tmp_path / "source", tmp_path / "target"
        source.write_bytes(b"content")
        monkeypatch.setattr(
            snapshots_mod.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1),
        )

        snapshots_mod._clone_file(source, target)

        assert target.is_file(), "no copy was made"
        assert target.read_bytes() == b"content"


class TestVerify:
    def test_a_sound_snapshot_is_marked_good_without_the_live_database(self, live, store):
        name = store.take("s1")
        assert store.is_verified(name) is False
        live.close()
        storage.db_path().unlink()

        assert store.verify(name) is True
        assert store.is_verified(name) is True
        # Restoring a verified snapshot means copying this one file: it is no longer
        # in WAL mode (header read and write versions) and holds everything alone.
        assert (store.directory / name).read_bytes()[18:20] == b"\x01\x01"
        alone = store.directory.parent / "restored.sqlite3"
        shutil.copyfile(store.directory / name, alone)
        assert _message_ids(alone) == [MESSAGE_ID]

    @pytest.mark.parametrize("content", [b"", b"not a database" * 100])
    def test_a_file_that_is_not_the_bus_database_is_never_marked_good(self, store, content):
        store.directory.mkdir()
        (store.directory / "s1.sqlite3").write_bytes(content)

        assert store.verify("s1.sqlite3") is False
        assert store.is_verified("s1.sqlite3") is False

    def test_a_database_that_fails_the_integrity_check_is_not_marked_good(self, store):
        store.directory.mkdir()
        path = store.directory / "s1.sqlite3"
        conn = sqlite3.connect(str(path))
        conn.execute("create table messages(id text)")
        conn.executemany("insert into messages values (?)", [("x" * 200,) for _ in range(500)])
        conn.commit()
        page = conn.execute("pragma page_size").fetchone()[0]
        conn.close()
        # Garbage over a data page: the schema still reads, the check does not pass.
        data = bytearray(path.read_bytes())
        data[2 * page:3 * page] = b"\xff" * page
        path.write_bytes(bytes(data))

        assert store.verify("s1.sqlite3") is False
        assert store.is_verified("s1.sqlite3") is False

    def test_a_readable_database_the_check_rejects_is_not_marked_good(self, store):
        store.directory.mkdir()
        conn = sqlite3.connect(str(store.directory / "s1.sqlite3"))
        # The check answers instead of raising: its verdict has to be read.
        conn.execute("create table messages(id text check (id <> 'bad'))")
        conn.execute("pragma ignore_check_constraints = on")
        conn.execute("insert into messages values ('bad')")
        conn.commit()
        conn.close()

        assert store.verify("s1.sqlite3") is False
        assert store.is_verified("s1.sqlite3") is False

    def test_a_missing_snapshot_does_not_create_one(self, store):
        store.directory.mkdir()

        assert store.verify("gone.sqlite3") is False
        assert list(store.directory.iterdir()) == []


class TestRemove:
    def test_a_snapshot_goes_with_its_companions_and_mark(self, live, store):
        name = store.take("s1")
        store.verify(name)
        kept = store.take("s2")

        store.remove(name)

        assert store.names() == [kept]
        assert [p.name for p in store.directory.glob("s1*")] == []
