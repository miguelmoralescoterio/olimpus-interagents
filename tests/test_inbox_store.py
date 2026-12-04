"""The by-name inbox and the ack, at the storage port.

Every case pins the exact state a message ends in. `acked` means the client
process printed the message; only `processed` follows an answer.
"""

from __future__ import annotations

import pytest

from bin import storage

pytestmark = pytest.mark.usefixtures("no_direct_ttl")

T0 = "2026-11-02T10:00:00+00:00"
T1 = "2026-11-02T11:00:00+00:00"
T2 = "2026-11-02T12:00:00+00:00"
T3 = "2026-11-02T13:00:00+00:00"
NOW = T2
WINDOW_START = "2026-11-01T12:00:00+00:00"


@pytest.fixture
def store(tmp_data_dir):
    opened = storage.SqliteMessageStore.open(tmp_data_dir / "interagents.sqlite3")
    yield opened
    opened.close()


def _session(store, session_id, name):
    store.upsert_session(
        session_id=session_id, name=name, label="claude", cwd="/tmp", pid=1,
        connected_at=T0, last_seen_at=T0,
    )


def _direct(store, message_id, *, session="luffy-old", to_name="luffy", kind="direct",
            created_at=T0, expires_at=None):
    store.store_message(
        message_id=message_id, kind=kind, from_session_id="milk-1", from_name="milk",
        from_agent="claude", text=f"text {message_id}", created_at=created_at,
        recipients=[session], to_session_id=session, to_name=to_name, expires_at=expires_at,
    )


def _inbox_row(store, message_id):
    row = store.connection.execute(
        "select * from inbox where message_id = ?", (message_id,),
    ).fetchone()
    return None if row is None else dict(row)


def _delivery(store, message_id, session_id):
    row = store.connection.execute(
        "select delivery_state, delivered_at from message_deliveries "
        "where message_id = ? and session_id = ?",
        (message_id, session_id),
    ).fetchone()
    return None if row is None else (row["delivery_state"], row["delivered_at"])


def _states(store, name="luffy", now=NOW):
    return {row["message_id"]: row["state"] for row in store.inbox_for_name(name=name, now=now)}


class TestInboxFiling:
    def test_a_direct_message_is_filed_under_the_recipient_name_as_accepted(self, store):
        _direct(store, "m1", expires_at=T3)

        assert _inbox_row(store, "m1") == {
            "message_id": "m1", "recipient_name": "luffy", "accepted_at": T0,
            "delivered_at": None, "acked_at": None, "replied_at": None, "expires_at": T3,
            "expired_notified_at": None,
        }
        assert _states(store) == {"m1": "accepted"}

    def test_a_broadcast_is_not_filed_in_any_inbox(self, store):
        store.store_message(
            message_id="b1", kind="broadcast", from_session_id="milk-1", from_name="milk",
            from_agent="claude", text="all", created_at=T0, recipients=["luffy-old"],
        )

        assert _inbox_row(store, "b1") is None

    def test_a_broadcast_that_names_a_recipient_is_still_not_filed(self, store):
        store.store_message(
            message_id="b2", kind="broadcast", from_session_id="milk-1", from_name="milk",
            from_agent="claude", text="all", created_at=T0, recipients=["luffy-old"],
            to_name="luffy",
        )

        assert _inbox_row(store, "b2") is None

    def test_a_direct_without_a_recipient_name_is_not_filed(self, store):
        _direct(store, "anon", to_name="")

        assert _inbox_row(store, "anon") is None

    def test_creating_the_inbox_twice_keeps_the_rows(self, store):
        _direct(store, "m1")

        storage.ensure_inbox(store.connection)

        assert _states(store) == {"m1": "accepted"}

    def test_the_inbox_does_not_raise_the_schema_version(self, store):
        version = store.connection.execute("pragma user_version").fetchone()[0]

        assert version == storage.SCHEMA_VERSION == 2


class TestAck:
    def test_ack_marks_the_delivery_delivered_never_read(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")

        assert store.ack_delivery(message_id="m1", session_id="luffy-1", acked_at=T1) is True

        assert _delivery(store, "m1", "luffy-1") == ("delivered", T1)
        assert _inbox_row(store, "m1")["acked_at"] == T1
        assert _inbox_row(store, "m1")["delivered_at"] == T1
        assert _states(store) == {"m1": "acked"}

    def test_ack_does_not_downgrade_a_read_delivery(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")
        store.mark_read(message_id="m1", session_id="luffy-1", read_at=T1)

        assert store.ack_delivery(message_id="m1", session_id="luffy-1", acked_at=T2) is True

        assert _delivery(store, "m1", "luffy-1") == ("read", T1)
        assert _inbox_row(store, "m1")["acked_at"] == T2

    def test_a_second_ack_keeps_the_first_timestamp(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")
        store.ack_delivery(message_id="m1", session_id="luffy-1", acked_at=T1)

        store.ack_delivery(message_id="m1", session_id="luffy-1", acked_at=T3)

        assert _inbox_row(store, "m1")["acked_at"] == T1
        assert _delivery(store, "m1", "luffy-1") == ("delivered", T1)

    def test_ack_of_an_unknown_message_reports_false_and_creates_nothing(self, store):
        _session(store, "luffy-1", "luffy")

        assert store.ack_delivery(message_id="ghost", session_id="luffy-1", acked_at=T1) is False

        assert _delivery(store, "ghost", "luffy-1") is None

    def test_ack_of_a_failed_delivery_does_not_resurrect_it(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1", expires_at=T0)
        assert store.expire_undelivered(now=T1) == ["m1"]

        assert store.ack_delivery(message_id="m1", session_id="luffy-1", acked_at=T2) is False

        assert _delivery(store, "m1", "luffy-1")[0] == "failed"

    def test_a_session_of_another_name_cannot_ack_a_message_it_does_not_own(self, store):
        _session(store, "luffy-1", "luffy")
        _session(store, "zoro-1", "zoro")
        _direct(store, "m1", session="luffy-1")

        assert store.ack_delivery(message_id="m1", session_id="zoro-1", acked_at=T1) is False

        assert _delivery(store, "m1", "zoro-1") is None
        assert _inbox_row(store, "m1")["acked_at"] is None


class TestInboxStates:
    def test_legacy_delivered_has_no_ack(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")
        store.mark_delivered(message_id="m1", session_id="luffy-1", delivered_at=T1)

        assert _inbox_row(store, "m1")["delivered_at"] == T1
        assert _inbox_row(store, "m1")["acked_at"] is None
        assert _states(store) == {"m1": "delivered"}

    def test_legacy_read_counts_as_delivered_not_acked(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")
        store.mark_read(message_id="m1", session_id="luffy-1", read_at=T1)

        assert _states(store) == {"m1": "delivered"}

    @pytest.mark.parametrize(
        ("disposition", "expected_state", "replied_at"),
        [("replied", "processed", T1), ("skipped", "delivered", None),
         ("failed", "delivered", None), ("question_sent", "delivered", None)],
    )
    def test_only_a_reply_marks_the_message_processed(
        self, store, disposition, expected_state, replied_at,
    ):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")

        assert store.mark_disposition(
            message_id="m1", session_id="luffy-1", disposition=disposition, changed_at=T1,
        ) is True

        assert _inbox_row(store, "m1")["replied_at"] == replied_at
        assert _states(store) == {"m1": expected_state}

    def test_a_done_reply_through_the_server_path_marks_processed(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1")

        outcome = store.apply_reply_disposition(
            original_message_id="m1", replying_session_id="luffy-1",
            reply_message_id="r1", reply_text="done: ok", changed_at=T1,
        )

        assert outcome == "replied"
        assert _states(store) == {"m1": "processed"}

    def test_an_unreceived_message_past_its_expiry_is_listed_as_expired(self, store):
        _direct(store, "pulse", expires_at=T1)

        assert _states(store, now=T2) == {"pulse": "expired"}
        assert _states(store, now=T0) == {"pulse": "accepted"}

    def test_an_expired_message_keeps_its_trace_in_both_ledgers(self, store):
        _direct(store, "pulse", expires_at=T1)

        closed = store.expire_undelivered(now=T2)

        assert closed == ["pulse"]
        trace = store.connection.execute(
            "select delivery_state, disposition, failure_reason, failed_at "
            "from message_deliveries where message_id = 'pulse'"
        ).fetchone()
        assert tuple(trace) == ("failed", "failed", "expired", T2)
        assert _states(store, now=T2) == {"pulse": "expired"}

    def test_received_wins_over_expired(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "m1", session="luffy-1", expires_at=T1)
        store.mark_delivered(message_id="m1", session_id="luffy-1", delivered_at=T0)

        assert _states(store, now=T3) == {"m1": "delivered"}

    def test_the_listing_never_carries_message_text(self, store):
        _direct(store, "m1")

        (row,) = store.inbox_for_name(name="luffy", now=NOW)

        assert sorted(row) == [
            "accepted_at", "acked_at", "created_at", "delivered_at", "expires_at",
            "from_agent", "from_name", "message_id", "replied_at", "state",
        ]
        assert row["from_name"] == "milk"

    def test_the_listing_is_newest_first_per_name_and_bounded(self, store):
        _direct(store, "a", created_at=T0)
        _direct(store, "b", created_at=T1)
        _direct(store, "c", created_at=T2, to_name="zoro")

        listed = store.inbox_for_name(name="luffy", now=NOW, limit=1)

        assert [row["message_id"] for row in listed] == ["b"]
        assert [r["message_id"] for r in store.inbox_for_name(name="zoro", now=NOW)] == ["c"]
        assert store.inbox_for_name(name="nobody", now=NOW) == []


class TestPendingInbox:
    def test_a_message_filed_under_an_older_session_of_the_name_is_owed(self, store):
        _session(store, "luffy-old", "luffy")
        _session(store, "luffy-new", "luffy")
        _direct(store, "m1", session="luffy-old")

        owed = store.pending_inbox(session_id="luffy-new", name="luffy", now=NOW)

        assert [row["id"] for row in owed] == ["m1"]
        assert type(owed[0]) is dict
        assert owed[0]["text"] == "text m1"

    def test_own_pending_deliveries_are_owed_broadcasts_included(self, store):
        _session(store, "luffy-1", "luffy")
        store.store_message(
            message_id="b1", kind="broadcast", from_session_id="milk-1", from_name="milk",
            from_agent="claude", text="all", created_at=T0, recipients=["luffy-1"],
        )
        _direct(store, "m1", session="luffy-1", created_at=T1)

        owed = store.pending_inbox(session_id="luffy-1", name="luffy", now=NOW)

        assert [row["id"] for row in owed] == ["b1", "m1"]

    def test_the_new_session_adopts_the_message_when_it_receives_it(self, store):
        _session(store, "luffy-old", "luffy")
        _session(store, "luffy-new", "luffy")
        _direct(store, "m1", session="luffy-old")

        assert store.mark_delivered(
            message_id="m1", session_id="luffy-new", delivered_at=T1,
        ) is True

        assert _delivery(store, "m1", "luffy-new") == ("delivered", T1)
        assert store.pending_inbox(session_id="luffy-new", name="luffy", now=NOW) == []
        assert _states(store) == {"m1": "delivered"}

    def test_a_session_of_another_name_cannot_adopt_or_see_it(self, store):
        _session(store, "luffy-old", "luffy")
        _session(store, "zoro-1", "zoro")
        _direct(store, "m1", session="luffy-old")

        assert store.pending_inbox(session_id="zoro-1", name="zoro", now=NOW) == []
        assert store.mark_delivered(message_id="m1", session_id="zoro-1", delivered_at=T1) is False
        assert _delivery(store, "m1", "zoro-1") is None
        assert _inbox_row(store, "m1")["delivered_at"] is None

    def test_a_message_another_session_of_the_name_received_is_not_owed_again(self, store):
        _session(store, "luffy-old", "luffy")
        _session(store, "luffy-new", "luffy")
        _direct(store, "m1", session="luffy-old")
        store.mark_delivered(message_id="m1", session_id="luffy-old", delivered_at=T1)

        assert store.pending_inbox(session_id="luffy-new", name="luffy", now=NOW) == []

    def test_an_expired_message_is_not_owed(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "pulse", session="luffy-1", expires_at=T1)
        _direct(store, "alive", session="luffy-1", expires_at=T3, created_at=T1)

        owed = store.pending_inbox(session_id="luffy-1", name="luffy", now=NOW)

        assert [row["id"] for row in owed] == ["alive"]

    def test_the_limit_applies_after_ordering_oldest_first(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "late", session="luffy-1", created_at=T2)
        _direct(store, "early", session="luffy-1", created_at=T0)
        _direct(store, "mid", session="luffy-1", created_at=T1)

        owed = store.pending_inbox(session_id="luffy-1", name="luffy", now=NOW, limit=2)

        assert [row["id"] for row in owed] == ["early", "mid"]

    def test_an_empty_name_matches_no_inbox(self, store):
        _direct(store, "m1", to_name="luffy")

        assert store.pending_inbox(session_id="nobody", name="", now=NOW) == []


def _owed(store, session_id):
    return [r["id"] for r in store.pending_replay_for_agent(
        name="luffy", session_id=session_id, now=NOW, since=WINDOW_START,
    )]


class TestReceivedQueuedIsNotPushedAgain:
    """Failure 6: a `queued` message already delivered to a non-Claude listener
    was pushed again to every new session."""

    def test_a_queued_message_some_session_received_is_not_owed(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "q1", session="luffy-1", kind="queued")
        store.mark_delivered(message_id="q1", session_id="luffy-1", delivered_at=T1)

        assert (_owed(store, "luffy-1"), _owed(store, "luffy-2")) == ([], [])

    @pytest.mark.parametrize("state", ["delivered", "read"])
    def test_a_receipt_an_older_build_left_unstamped_in_the_inbox_still_counts(
        self, store, state,
    ):
        _direct(store, "q1", session="luffy-1", kind="queued")
        store.connection.execute("update message_deliveries set delivery_state = ?", (state,))
        store.connection.execute(
            "insert into message_deliveries (message_id, session_id, delivery_state, disposition)"
            " values ('q1', 'luffy-0', 'pending', 'none')"
        )

        assert (_inbox_row(store, "q1")["delivered_at"], _owed(store, "luffy-2")) == (None, [])

    def test_a_queued_message_nobody_received_is_owed_to_the_next_session(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "q1", session="luffy-1", kind="queued")

        assert _owed(store, "luffy-2") == ["q1"]
        assert _delivery(store, "q1", "luffy-2") is None

    def test_a_new_session_gets_its_delivery_only_by_receiving(self, store):
        _session(store, "luffy-1", "luffy")
        _direct(store, "q1", session="luffy-1", kind="queued")
        _session(store, "luffy-2", "luffy")

        store.mark_delivered(message_id="q1", session_id="luffy-2", delivered_at=T1)

        assert _delivery(store, "q1", "luffy-2") == ("delivered", T1)
        assert _owed(store, "luffy-3") == []

    @pytest.mark.parametrize("closed_by, owed", [("luffy-1", []), ("luffy-2", ["q1"])])
    def test_a_delivery_the_session_already_closed_is_not_pushed_to_it_again(
        self, store, closed_by, owed,
    ):
        _direct(store, "q1", session="luffy-1", kind="queued")
        store.connection.execute(
            "insert into message_deliveries (message_id, session_id, delivery_state, disposition)"
            " values ('q1', 'luffy-2', 'pending', 'none')"
        )
        store.connection.execute(
            "update message_deliveries set delivery_state = 'failed' where session_id = ?",
            (closed_by,),
        )

        assert _owed(store, "luffy-1") == owed

    def test_a_message_whose_every_delivery_failed_is_not_owed(self, store):
        _direct(store, "q1", session="luffy-1", kind="queued")
        store.connection.execute(
            "update message_deliveries set delivery_state = 'failed' where message_id = 'q1'"
        )

        assert _owed(store, "luffy-2") == []

    def test_no_name_is_owed_nothing(self, store):
        _direct(store, "q1", session="luffy-1", kind="queued")

        assert store.pending_replay_for_agent(name="", session_id="luffy-1", now=NOW) == []
