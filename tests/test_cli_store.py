"""drain, state and the MCP server reach the message store only through the port.

The by-name inbox is what lets a new session with the same name pick up what
was filed for the old one.
"""

from __future__ import annotations

import json

import pytest

from bin import bootstrap, drain, mcp_stdio, state, storage

pytestmark = pytest.mark.usefixtures("no_direct_ttl")

T0 = "2026-11-02T10:00:00+00:00"
T1 = "2026-11-02T11:00:00+00:00"
LISTENER = {"session_id": "luffy-new", "name": "luffy", "listener_pid": 0}


@pytest.fixture
def db(tmp_data_dir):
    store = storage.SqliteMessageStore.open()
    for session_id in ("luffy-old", "luffy-new"):
        store.upsert_session(
            session_id=session_id, name="luffy", label="claude", cwd="/tmp", pid=1,
            connected_at=T0, last_seen_at=T0,
        )
    yield store
    store.close()


def _file(store, message_id, *, session="luffy-old", text=None, to_name="luffy", kind="direct"):
    store.store_message(
        message_id=message_id, kind=kind, from_session_id="milk-1", from_name="milk",
        from_agent="claude", text=text or f"text {message_id}", created_at=T0,
        recipients=[session], to_session_id=session, to_name=to_name,
    )


def _state_of(store, message_id, session_id):
    row = store.connection.execute(
        "select delivery_state from message_deliveries where message_id = ? and session_id = ?",
        (message_id, session_id),
    ).fetchone()
    return None if row is None else row["delivery_state"]


@pytest.fixture
def listener(monkeypatch):
    monkeypatch.setattr(drain.discover, "find_listener_state_with_path", lambda: (LISTENER, None))
    monkeypatch.setattr(state.discover, "find_listener_state", lambda: LISTENER)
    monkeypatch.setattr(mcp_stdio.discover, "find_listener_state", lambda: LISTENER)
    return LISTENER


class TestBootstrapReaders:
    def test_a_reader_gets_nothing_when_no_database_exists_and_creates_none(self, tmp_data_dir):
        assert bootstrap.open_existing_store() is None
        assert not storage.db_path().exists()

    def test_a_reader_gets_nothing_while_persistence_is_off(self, db, monkeypatch):
        monkeypatch.setenv(storage.SQLITE_ENABLED_ENV, "off")

        assert bootstrap.open_existing_store() is None

    def test_a_reader_opens_the_existing_database(self, db):
        reader = bootstrap.open_existing_store()
        try:
            assert isinstance(reader, storage.SqliteMessageStore)
        finally:
            reader.close()

    def test_a_forced_open_works_while_persistence_is_off_and_a_plain_one_refuses(
        self, db, monkeypatch,
    ):
        monkeypatch.setenv(storage.SQLITE_ENABLED_ENV, "off")

        forced = bootstrap.open_store(force=True)
        forced.close()
        with pytest.raises(RuntimeError, match="disabled by INTERAGENTS_SQLITE_ENABLED"):
            bootstrap.open_store()


class TestDrainByName:
    def test_a_new_session_drains_what_was_filed_for_the_old_one_and_only_once(
        self, db, listener, capsys,
    ):
        _file(db, "m1", session="luffy-old", text="review #12")

        assert drain.drain(limit=10) == 0
        first = capsys.readouterr().out
        assert drain.drain(limit=10) == 0
        second = capsys.readouterr().out

        assert first == '[interagents msg=m1 from="milk" "claude"] review #12\n'
        assert second == ""
        assert _state_of(db, "m1", "luffy-new") == "delivered"
        assert db.inbox_for_name(name="luffy", now=T1)[0]["state"] == "delivered"

    def test_peek_prints_without_receiving(self, db, listener, capsys):
        _file(db, "m1")

        drain.drain(limit=10, mark_read=False)
        peeked = capsys.readouterr().out
        drain.drain(limit=10, mark_read=False)
        again = capsys.readouterr().out

        assert peeked == again == '[interagents msg=m1 from="milk" "claude"] text m1\n'
        assert _state_of(db, "m1", "luffy-new") is None
        assert db.inbox_for_name(name="luffy", now=T1)[0]["state"] == "accepted"

    def test_the_limit_caps_one_drain_and_the_rest_waits(self, db, listener, capsys):
        _file(db, "m1")
        _file(db, "m2")

        drain.drain(limit=1)
        first = capsys.readouterr().out
        drain.drain(limit=1)
        second = capsys.readouterr().out

        assert (first.count("msg=m1"), first.count("msg=m2")) == (1, 0)
        assert (second.count("msg=m1"), second.count("msg=m2")) == (0, 1)

    def test_a_message_for_another_name_is_not_drained(self, db, listener, capsys):
        _file(db, "m1", to_name="zoro")

        drain.drain(limit=10)

        assert capsys.readouterr().out == ""

    def test_without_a_database_nothing_is_printed_and_none_is_created(
        self, tmp_data_dir, listener, capsys,
    ):
        assert drain._drain_sqlite(LISTENER, 10, True) == 0
        assert not storage.db_path().exists()

    def test_an_unusable_store_is_reported_not_swallowed(self, db, monkeypatch, capsys):
        def broken():
            raise RuntimeError("store down")

        monkeypatch.setattr(drain.bootstrap, "open_existing_store", broken)

        emitted = drain._drain_sqlite(LISTENER, 10, True)

        assert emitted == 0
        assert capsys.readouterr().err == (
            "interagents: message store unavailable, using the log: store down\n"
        )


class TestStateCommands:
    def _run(self, capsys, *argv):
        code = state.main_from_args(list(argv))
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    def test_inbox_lists_states_without_any_message_text(self, db, listener, capsys):
        _file(db, "m1", text="secret body")
        _file(db, "m2")
        db.ack_delivery(message_id="m2", session_id="luffy-old", acked_at=T1)

        code, out, _ = self._run(capsys, "inbox")

        listed = {row["message_id"]: row["state"] for row in json.loads(out)}
        assert (code, listed) == (0, {"m1": "accepted", "m2": "acked"})
        assert "secret body" not in out

    def test_inbox_of_another_name_by_flag_and_limit(self, db, capsys):
        _file(db, "z1", to_name="zoro")
        _file(db, "z2", to_name="zoro")

        code, out, _ = self._run(capsys, "inbox", "--name", "zoro", "--limit", "1")

        assert (code, [row["message_id"] for row in json.loads(out)]) == (0, ["z2"])

    def test_inbox_needs_a_name_when_not_connected(self, db, monkeypatch, capsys):
        monkeypatch.setattr(state.discover, "find_listener_state", lambda: None)

        code, out, err = self._run(capsys, "inbox")

        assert (code, out, err) == (1, "", "no name: pass --name or connect first\n")

    def test_get_message_labels_the_body_untrusted(self, db, capsys):
        _file(db, "m1", text="hello")

        code, out, _ = self._run(capsys, "get-message", "m1")

        assert code == 0
        assert json.loads(out)["text"] == f"{state.UNTRUSTED_PREFIX}\n\nhello"

    def test_get_message_of_an_unknown_id_fails(self, db, capsys):
        code, out, err = self._run(capsys, "get-message", "ghost")

        assert (code, out, err) == (1, "", "message not found: ghost\n")

    def test_export_redacts_text_unless_asked(self, db, capsys):
        _file(db, "m1", text="hello")

        _, redacted, _ = self._run(capsys, "export", "--table", "messages")
        _, full, _ = self._run(capsys, "export", "--table", "messages", "--include-text")

        assert json.loads(redacted)["messages"][0]["text"] == storage.REDACTED_MESSAGE_TEXT
        assert json.loads(full)["messages"][0]["text"] == "hello"

    def test_export_works_while_runtime_persistence_is_off(self, db, monkeypatch, capsys):
        monkeypatch.setenv(storage.SQLITE_ENABLED_ENV, "off")

        code, out, _ = self._run(capsys, "export", "--table", "sessions")

        assert code == 0
        assert {row["id"] for row in json.loads(out)["sessions"]} == {"luffy-old", "luffy-new"}

    def test_mark_read_acts_on_this_listeners_delivery(self, db, listener, capsys):
        _file(db, "m1", session="luffy-new")

        code, out, _ = self._run(capsys, "mark-read", "m1")

        assert (code, out) == (0, "marked read\n")
        assert _state_of(db, "m1", "luffy-new") == "read"

    def test_mark_read_adopts_a_message_filed_under_the_old_session(self, db, listener, capsys):
        _file(db, "m1", session="luffy-old")

        code, out, _ = self._run(capsys, "mark-read", "m1")

        assert (code, out) == (0, "marked read\n")
        assert _state_of(db, "m1", "luffy-new") == "read"

    def test_mark_read_of_an_unknown_message_fails(self, db, listener, capsys):
        code, out, err = self._run(capsys, "mark-read", "ghost")

        assert (code, out, err) == (1, "", "message delivery not found\n")

    @pytest.mark.parametrize(
        ("command", "extra", "expected_state"),
        [("mark-replied", ["--reply-message-id", "r1"], "processed"),
         ("mark-skipped", ["--reason", "later"], "delivered"),
         ("mark-failed", ["--reason", "broken"], "delivered")],
    )
    def test_dispositions_close_the_delivery_and_only_a_reply_is_processed(
        self, db, listener, capsys, command, extra, expected_state,
    ):
        _file(db, "m1", session="luffy-new")

        code, out, _ = self._run(capsys, command, "m1", *extra)

        assert code == 0
        assert out == f"marked {command.removeprefix('mark-')}\n"
        assert db.inbox_for_name(name="luffy", now=T1)[0]["state"] == expected_state

    def test_a_disposition_for_an_unknown_message_fails(self, db, listener, capsys):
        code, _, err = self._run(capsys, "mark-skipped", "ghost")

        assert (code, err) == (1, "message delivery not found\n")

    def test_not_connected_is_reported(self, db, monkeypatch, capsys):
        monkeypatch.setattr(state.discover, "find_listener_state", lambda: None)

        code, _, err = self._run(capsys, "mark-read", "m1")

        assert (code, err) == (1, "not connected; run interagents connect first\n")


class TestMcpTools:
    def _call(self, name, **arguments):
        response = mcp_stdio._handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        result = response["result"]
        return result["isError"], result["content"][0]["text"]

    def test_get_message_reads_through_the_port(self, db):
        _file(db, "m1", text="hello")

        is_error, text = self._call("interagents_get_message", message_id="m1")

        assert is_error is False
        assert json.loads(text)["text"] == mcp_stdio.UNTRUSTED_PREFIX + "hello"

    def test_mark_read_adopts_through_the_port(self, db, listener):
        _file(db, "m1", session="luffy-old")

        is_error, text = self._call("interagents_mark_read", message_id="m1")

        assert (is_error, text) == (False, "marked read")
        assert _state_of(db, "m1", "luffy-new") == "read"

    def test_drained_lines_are_marked_delivered_on_the_current_session(self, db, listener):
        _file(db, "m1", session="luffy-old")
        _file(db, "m2", session="luffy-old")

        mcp_stdio._mark_drained_messages_delivered(
            '[interagents msg=m1 from="milk"] a\nnot a message line\n',
        )

        assert _state_of(db, "m1", "luffy-new") == "delivered"
        assert _state_of(db, "m2", "luffy-new") is None

    def test_mark_replied_is_processed_in_the_inbox(self, db, listener):
        _file(db, "m1", session="luffy-new")

        is_error, text = self._call(
            "interagents_mark_replied", message_id="m1", reply_message_id="r1",
        )

        assert (is_error, text) == (False, "marked replied")
        assert db.inbox_for_name(name="luffy", now=T1)[0]["state"] == "processed"

    def test_get_message_of_an_unknown_id_is_an_error(self, db):
        is_error, text = self._call("interagents_get_message", message_id="ghost")

        assert (is_error, text) == (True, "message not found: ghost")

    def test_a_message_resource_reads_through_the_port(self, db):
        _file(db, "m1", text="hello")

        result = mcp_stdio._read_resource("interagents://messages/m1")

        (content,) = result["contents"]
        assert content["uri"] == "interagents://messages/m1"
        assert json.loads(content["text"])["text"] == mcp_stdio.UNTRUSTED_PREFIX + "hello"

    def test_a_resource_for_an_unknown_message_is_refused(self, db):
        with pytest.raises(ValueError, match="message not found: ghost"):
            mcp_stdio._read_resource("interagents://messages/ghost")
