"""A named agent outlives its connections, and `list` says when it is not everybody."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import websockets

from bin import client as client_mod
from bin import discover, presence, shared, storage
from bin import list as list_cli
from bin.ports import LifecycleEvent
from bin.server import Server
from tests.test_ack_and_zombies import _GhostSocket, _agent, _next, _plant_ghost, _settle

T0 = "2026-12-01T10:00:00+00:00"
T1 = "2026-12-01T10:30:00+00:00"
T2 = "2026-12-01T11:00:00+00:00"
STARTED = 1000.0
WARMUP = 30.0
WINDOW = 300.0
GRACE = 120.0


class Recorder:
    def __init__(self):
        self.events: list[LifecycleEvent] = []

    def on_lifecycle(self, event):
        self.events.append(event)

    def seen(self):
        return [(e.kind, e.name, e.session_id, e.reason) for e in self.events]


class Exploding:
    def on_lifecycle(self, event):
        raise RuntimeError("observer exploded")


@pytest.fixture
async def buses(tmp_data_dir, free_port):
    """Start servers on the same data dir, one after another."""
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    running = []

    async def start(**kwargs):
        srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10, **kwargs)
        task = asyncio.create_task(srv.serve())
        await srv.wait_ready()
        running.append((srv, task))
        return srv, free_port, token

    async def stop(srv):
        task = next(t for s, t in running if s is srv)
        running.remove((srv, task))
        srv.stop()
        await asyncio.wait_for(task, timeout=3.0)

    start.stop = stop
    yield start
    for srv, task in list(running):
        await stop(srv)


async def _listing(ws):
    await ws.send(json.dumps({"op": "list"}))
    return await _next(ws, "list_ok")


def _missing(listing):
    return [(m["name"], m["reason"]) for m in listing["missing"]]


def _agent_row(srv, name):
    row = srv._store.connection.execute("select * from agents where name = ?", (name,)).fetchone()
    return dict(row) if row else None


async def _gone(srv, name):
    await _settle(lambda: (_agent_row(srv, name) or {}).get("status") == "left")


async def _send(ws, to, text):
    await ws.send(json.dumps({"op": "send", "to": to, "text": text}))


class TestRoster:
    @pytest.mark.parametrize(
        "reason", [presence.DROPPED, presence.EVICTED, presence.SERVER_RESTART],
    )
    def test_an_unasked_departure_is_missing_until_the_window_closes(self, reason):
        roster = presence.Roster(
            started=0.0, warmup_seconds=0, window_seconds=WINDOW, grace_seconds=GRACE,
        )
        roster.left("kanon", reason, STARTED)

        assert [m.name for m in roster.report(STARTED).missing] == ["kanon"]
        inside = roster.report(STARTED + WINDOW - 1)
        outside = roster.report(STARTED + WINDOW)

        assert inside.missing == (presence.Missing("kanon", reason, int(WINDOW - 1)),)
        assert (inside.partial, outside.partial, outside.missing) == (True, False, ())

    @pytest.mark.parametrize("age, missed", [(GRACE - 1, []), (GRACE, ["kanon"])])
    def test_a_listener_that_said_goodbye_is_missed_only_after_the_grace(self, age, missed):
        roster = presence.Roster(
            started=0.0, warmup_seconds=0, window_seconds=WINDOW, grace_seconds=GRACE,
        )
        roster.left("kanon", presence.STOPPED, STARTED)

        assert [m.name for m in roster.report(STARTED + age).missing] == missed
        assert [m.name for m in roster.report(STARTED + GRACE).missing] == ["kanon"]

    @pytest.mark.parametrize("grace, used, clamped", [
        (WINDOW - 1, WINDOW - 1, False),
        (WINDOW, WINDOW / 2, True),
        (10 * WINDOW, WINDOW / 2, True),
        (float("inf"), WINDOW / 2, True),
    ])
    def test_no_grace_can_keep_a_stopped_agent_from_ever_being_reported(
        self, grace, used, clamped,
    ):
        roster = presence.Roster(
            started=0.0, warmup_seconds=0, window_seconds=WINDOW, grace_seconds=grace,
        )
        roster.left("kanon", presence.STOPPED, STARTED)

        report = roster.report(STARTED + used)

        assert (roster.grace_seconds, roster.grace_clamped) == (used, clamped)
        assert [m.name for m in report.missing] == ["kanon"]

    @pytest.mark.parametrize("reason", [presence.DISCONNECTED, presence.RENAMED])
    def test_a_deliberate_departure_is_not_missed_and_clears_an_earlier_drop(self, reason):
        roster = presence.Roster(started=0.0, warmup_seconds=0, window_seconds=WINDOW)
        roster.left("kanon", presence.DROPPED, STARTED)
        roster.left("kanon", reason, STARTED + 1)

        assert roster.report(STARTED + 2).missing == ()

    def test_coming_back_stops_being_missed_and_nameless_agents_never_are(self):
        roster = presence.Roster(started=0.0, warmup_seconds=0, window_seconds=WINDOW)
        roster.left("kanon", presence.DROPPED, STARTED)
        roster.left("", presence.DROPPED, STARTED)
        roster.joined("kanon")

        assert roster.report(STARTED + 1) == presence.Report(warming_up=False, missing=())

    @pytest.mark.parametrize("age, warming", [(WARMUP - 1, True), (WARMUP, False)])
    def test_a_young_server_declares_itself_partial(self, age, warming):
        roster = presence.Roster(started=STARTED, warmup_seconds=WARMUP, window_seconds=WINDOW)

        report = roster.report(STARTED + age)

        assert (report.warming_up, report.partial) == (warming, warming)

    @pytest.mark.parametrize("count, oldest, min_count, expected", [
        (5, T0, 5, True),
        (4, T0, 5, False),
        (5, T1, 5, True),
        (5, "2026-12-01T10:30:01+00:00", 5, False),
        (5, None, 5, False),
        (50, T0, 0, False),
    ])
    def test_unread_needs_both_the_count_and_the_wait(self, count, oldest, min_count, expected):
        verdict = presence.looks_unread(
            count=count, oldest_at=oldest, now=T2, min_count=min_count, min_seconds=1800,
        )

        assert verdict is expected


class TestAgentRecord:
    @pytest.fixture
    def conn(self, tmp_data_dir):
        connection = storage.connect()
        yield connection
        connection.close()

    def _row(self, conn):
        return dict(conn.execute("select * from agents where name = 'kanon'").fetchone())

    def test_the_identity_survives_a_new_session_of_the_same_name(self, conn):
        first = storage.agent_joined(conn, name="kanon", label="claude", session_id="s1", at=T0)
        again = storage.agent_joined(conn, name="kanon", label="codex", session_id="s2", at=T1)

        assert (first, again) == (False, True)
        assert self._row(conn) == {
            "name": "kanon", "label": "codex", "session_id": "s2", "status": "online",
            "left_reason": None, "first_seen_at": T0, "last_seen_at": T1, "left_at": None,
            "last_spoke_at": None, "connects": 2, "ended_session_id": None,
        }

    def test_the_late_close_of_a_replaced_session_does_not_take_the_name_offline(self, conn):
        storage.agent_joined(conn, name="kanon", label="", session_id="s1", at=T0)
        storage.agent_joined(conn, name="kanon", label="", session_id="s2", at=T1)

        stale = storage.agent_left(
            conn, name="kanon", session_id="s1", at=T2, reason=presence.DROPPED,
        )

        assert stale is False
        assert (self._row(conn)["status"], self._row(conn)["left_at"]) == ("online", None)

    def test_a_departure_records_why_and_when(self, conn):
        storage.agent_joined(conn, name="kanon", label="", session_id="s1", at=T0)

        left = storage.agent_left(
            conn, name="kanon", session_id="s1", at=T1, reason=presence.DROPPED,
        )

        row = self._row(conn)
        assert left is True
        assert (row["status"], row["left_reason"], row["left_at"]) == ("left", "dropped", T1)
        assert [tuple(r) for r in storage.departed_agents(conn, since=T1)] == [
            ("kanon", "dropped", T1),
        ]
        assert storage.departed_agents(conn, since=T2) == []

    def test_the_name_resolves_to_the_session_that_holds_it(self, conn):
        for sid, seen in (("current", T0), ("newer-but-not-holding", T2)):
            storage.upsert_session(
                conn, session_id=sid, name="kanon", label="", cwd="/tmp", pid=1,
                connected_at=seen, last_seen_at=seen,
            )
        storage.agent_joined(conn, name="kanon", label="", session_id="current", at=T0)

        assert storage.latest_session_for_name(conn, name="kanon") == "current"

    def test_a_purged_recorded_session_falls_back_to_the_sessions_table(self, conn):
        storage.upsert_session(
            conn, session_id="kept", name="kanon", label="", cwd="/tmp", pid=1,
            connected_at=T0, last_seen_at=T0,
        )
        storage.agent_joined(conn, name="kanon", label="", session_id="purged", at=T1)

        assert storage.latest_session_for_name(conn, name="kanon") == "kept"

    def test_only_directs_since_the_agent_last_spoke_count_as_unanswered(self, conn):
        storage.agent_joined(conn, name="kanon", label="", session_id="s1", at=T0)

        def file(message_id, at, expires_at=None):
            storage.store_message(
                conn, message_id=message_id, kind="direct", from_session_id="m",
                from_name="milk", from_agent="claude", text="x", created_at=at,
                recipients=["s1"], to_session_id="s1", to_name="kanon", expires_at=expires_at,
            )

        file("before", "2026-12-01T10:10:00+00:00")
        storage.agent_spoke(conn, name="kanon", at="2026-12-01T10:20:00+00:00")
        file("after-1", T1)
        file("after-2", "2026-12-01T10:40:00+00:00")
        file("lapsed", "2026-12-01T10:41:00+00:00", expires_at="2026-12-01T10:42:00+00:00")

        assert storage.unanswered_for_agent(conn, name="kanon", now=T2) == (2, T1)
        assert storage.unanswered_for_agent(conn, name="nobody", now=T2) == (0, None)

    def test_a_database_without_the_agents_table_gains_it(self, conn):
        conn.execute("drop table agents")
        conn.commit()

        storage.connect().close()

        assert storage.agent_joined(conn, name="kanon", label="", session_id="s", at=T0) is False


class TestIdentityOnTheBus:
    async def test_a_rearmed_listener_is_the_same_agent_and_the_hook_says_so(self, buses):
        hook = Recorder()
        srv, port, token = await buses(observers=(hook,))
        first, sid1, _ = await _agent(port, token, "kanon")
        born = _agent_row(srv, "kanon")["first_seen_at"]
        await first.close()
        await _gone(srv, "kanon")
        second, sid2, _ = await _agent(port, token, "kanon")
        await _settle(lambda: len(hook.events) == 3)
        row = _agent_row(srv, "kanon")
        await second.close()

        assert sid1 != sid2
        assert (row["session_id"], row["first_seen_at"], row["connects"]) == (sid2, born, 2)
        assert hook.seen()[:3] == [
            ("connected", "kanon", sid1, ""),
            ("left", "kanon", sid1, "dropped"),
            ("reconnected", "kanon", sid2, ""),
        ]

    async def test_a_broken_observer_does_not_stop_the_bus_or_the_others(self, buses, caplog):
        hook = Recorder()
        srv, port, token = await buses(observers=(Exploding(), hook))
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            ws, sid, welcome = await _agent(port, token, "kanon")
            await _settle(lambda: len(hook.events) == 1)
        await ws.close()

        assert welcome["op"] == "welcome"
        assert hook.seen()[:1] == [("connected", "kanon", sid, "")]
        assert "lifecycle observer failed on connected: observer exploded" in caplog.text

    async def test_a_nameless_agent_has_no_identity_record(self, buses):
        hook = Recorder()
        srv, port, token = await buses(observers=(hook,))
        ws, _, _ = await _agent(port, token, "")
        await ws.close()

        assert hook.events == []
        assert srv._store.connection.execute("select count(*) from agents").fetchone()[0] == 0


class TestPartialListing:
    async def test_a_dropped_agent_makes_the_listing_partial_until_it_returns(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        whole = await _listing(milk)
        await kanon.close()
        await _gone(srv, "kanon")
        short = await _listing(milk)
        back, _, _ = await _agent(port, token, "kanon")
        again = await _listing(milk)
        await back.close()
        await milk.close()

        assert (whole["partial"], whole["missing"]) == (False, [])
        assert (short["partial"], short["warming_up"]) == (True, False)
        assert _missing(short) == [("kanon", "dropped")]
        assert [s["name"] for s in short["sessions"]] == ["milk"]
        assert (again["partial"], again["missing"]) == (False, [])

    async def test_an_agent_that_got_its_welcome_is_not_listed_as_missing(self, buses):
        """The welcome is the only signal a client has; `list` must agree with it
        even while the server is still announcing the return to the others."""
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        await kanon.close()
        await _gone(srv, "kanon")
        announcing, release = asyncio.Event(), asyncio.Event()
        broadcast = srv._broadcast_event

        async def held_announcement(event, exclude=None):
            if event.get("op") == "peer_joined":
                announcing.set()
                await release.wait()
            await broadcast(event, exclude=exclude)

        srv._broadcast_event = held_announcement
        back, _, welcome = await _agent(port, token, "kanon")
        await announcing.wait()
        listing = await _listing(milk)
        release.set()
        await back.close()
        await milk.close()

        assert welcome["op"] == "welcome", "kanon was let back in"
        assert [s["name"] for s in listing["sessions"]] == ["milk", "kanon"]
        assert (listing["partial"], listing["missing"]) == (False, []), (
            "an agent with a welcome is reported as dropped"
        )

    async def test_saying_bye_leaves_the_listing_whole_during_the_grace(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        await kanon.send(json.dumps({"op": "bye"}))
        await _gone(srv, "kanon")
        listing = await _listing(milk)
        await milk.close()

        assert _agent_row(srv, "kanon")["left_reason"] == "stopped"
        assert (listing["partial"], listing["missing"]) == (False, [])

    async def test_who_said_bye_and_never_returned_is_missed_once_the_grace_ends(
        self, buses, monkeypatch,
    ):
        monkeypatch.setenv("INTERAGENTS_REARM_GRACE_SECONDS", "0")
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        await kanon.send(json.dumps({"op": "bye"}))
        await _gone(srv, "kanon")
        listing = await _listing(milk)
        await milk.close()

        assert _missing(listing) == [("kanon", "stopped")]

    @pytest.mark.parametrize("stopped, reason", [(True, "stopped"), (False, "dropped")])
    async def test_a_listener_says_goodbye_only_when_told_to_stop(
        self, buses, monkeypatch, stopped, reason,
    ):
        monkeypatch.setattr(client_mod.shared, "verify_server_identity", lambda h, p: True)
        monkeypatch.setattr(client_mod.spawn, "ensure_server_running", lambda *a, **kw: True)
        monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", str(900000 + int(stopped)))
        srv, port, _ = await buses()
        client = client_mod.Client(
            host="127.0.0.1", port=port, name="kanon", label="claude", idle_shutdown_minutes=10,
        )
        task = asyncio.create_task(client.run())
        await _settle(lambda: (_agent_row(srv, "kanon") or {}).get("status") == "online")
        if stopped:
            client.stop()  # what SIGTERM and SIGINT call
        else:
            client._connect_task.cancel()  # the connection ends, nobody asked to stop
        await _gone(srv, "kanon")
        recorded = _agent_row(srv, "kanon")["left_reason"]
        client.stop()
        await asyncio.wait_for(task, timeout=3.0)

        assert recorded == reason

    async def test_a_goodbye_that_cannot_be_sent_does_not_stop_the_stop(self):
        class Closed:
            async def send(self, _):
                raise OSError("gone")

        assert await client_mod.Client._say_goodbye(Closed()) is None

    async def test_an_agent_disconnected_on_purpose_is_not_missed(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        await milk.send(json.dumps({"op": "disconnect_peer", "name": "kanon"}))
        await _next(milk, "disconnected_ok")
        listing = await _listing(milk)
        await kanon.close()
        await milk.close()

        assert _agent_row(srv, "kanon")["left_reason"] == "disconnected"
        assert (listing["partial"], listing["missing"]) == (False, [])

    async def test_a_rename_moves_the_identity_without_missing_the_old_name(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, sid, _ = await _agent(port, token, "kanon")
        await kanon.send(json.dumps({"op": "rename", "name": "saga"}))
        await _next(kanon, "renamed")
        listing = await _listing(milk)
        await kanon.close()
        await milk.close()

        assert _agent_row(srv, "kanon")["left_reason"] == "renamed"
        assert _agent_row(srv, "saga")["session_id"] == sid
        assert (listing["partial"], listing["missing"]) == (False, [])

    async def test_whoever_was_on_the_previous_server_is_missing_from_the_next(self, buses):
        srv, port, token = await buses()
        kanon, _, _ = await _agent(port, token, "kanon")
        await buses.stop(srv)
        await kanon.close()
        after, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        listing = await _listing(milk)
        await milk.close()

        assert [m["name"] for m in listing["missing"]] == ["kanon"]
        assert listing["partial"] is True

    async def test_a_server_that_died_leaves_its_online_agents_as_missing(self, buses):
        conn = storage.connect()
        now = datetime.now(tz=timezone.utc)
        storage.agent_joined(conn, name="orphan", label="", session_id="s", at=now.isoformat())
        storage.agent_joined(conn, name="ancient", label="", session_id="a", at=T0)
        storage.agent_left(
            conn, name="ancient", session_id="a", reason=presence.DROPPED,
            at=(now - timedelta(seconds=2 * WINDOW)).isoformat(),
        )
        conn.close()

        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        listing = await _listing(milk)
        await milk.close()

        assert _missing(listing) == [("orphan", "server_restart")]

    async def test_a_server_just_started_says_so(self, buses, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_LIST_WARMUP_SECONDS", "30")
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        listing = await _listing(milk)
        await milk.close()

        assert (listing["partial"], listing["warming_up"], listing["missing"]) == (True, True, [])


class TestRosterSettings:
    @pytest.mark.parametrize("window, grace, warning", [
        ("300", "600", "INTERAGENTS_REARM_GRACE_SECONDS does not fit inside the 300s "
                       "missing window; using 150s"),
        ("0", "120", "INTERAGENTS_MISSING_WINDOW_SECONDS is 0: no agent is ever "
                     "reported missing"),
        ("300", "120", None),
    ])
    def test_a_setting_that_would_hide_agents_is_said_out_loud(
        self, tmp_data_dir, monkeypatch, caplog, window, grace, warning,
    ):
        monkeypatch.setenv("INTERAGENTS_MISSING_WINDOW_SECONDS", window)
        monkeypatch.setenv("INTERAGENTS_REARM_GRACE_SECONDS", grace)

        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            Server()

        assert [r.getMessage() for r in caplog.records] == ([warning] if warning else [])


class TestAbandonedSockets:
    async def test_the_sweep_drops_only_who_does_not_answer(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        ghost = _GhostSocket("hang")
        _plant_ghost(srv, "kanon", ghost)
        srv._liveness_timeout_seconds = 0.3
        await srv._sweep_unresponsive()
        assert "ghost-sid" not in srv._registry
        left = await _next(milk, "peer_left")
        listing = await _listing(milk)
        await milk.close()

        assert left == {"op": "peer_left", "session_id": "ghost-sid"}
        assert ghost.closed_with == (4001, "unresponsive")
        assert [s["name"] for s in listing["sessions"]] == ["milk"]
        assert _missing(listing) == [("kanon", "evicted")]

    async def test_the_sweep_runs_on_its_own_period(self, buses, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_LIVENESS_SWEEP_SECONDS", "0.05")
        monkeypatch.setenv("INTERAGENTS_LIVENESS_TIMEOUT_SECONDS", "0.2")
        srv, _, _ = await buses()
        _plant_ghost(srv, "kanon", _GhostSocket("closed"))

        await _settle(lambda: "ghost-sid" not in srv._registry)

        assert "ghost-sid" not in srv._registry

    async def test_period_zero_turns_the_sweep_off(self, buses, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_LIVENESS_SWEEP_SECONDS", "0")
        srv, _, _ = await buses()

        await asyncio.wait_for(srv._liveness_sweep_loop(), timeout=1.0)


class TestUnreadMark:
    @pytest.fixture(autouse=True)
    def low_threshold(self, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_UNREAD_COUNT", "2")
        monkeypatch.setenv("INTERAGENTS_UNREAD_MINUTES", "0")

    async def test_count_zero_turns_the_mark_off_without_even_looking(
        self, buses, monkeypatch,
    ):
        monkeypatch.setenv("INTERAGENTS_UNREAD_COUNT", "0")
        srv, port, token = await buses()
        looked = []
        monkeypatch.setattr(
            srv._store, "unanswered_for_agent",
            lambda **kw: looked.append(kw["name"]) or (50, T0),
        )
        milk, _, _ = await _agent(port, token, "milk")
        listing = await _listing(milk)
        await milk.close()

        assert looked == []
        assert [s for s in listing["sessions"] if "unanswered" in s] == []

    async def test_a_silent_receiver_is_marked_until_it_speaks(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        for text in ("uno", "dos"):
            await _send(milk, "kanon", text)
        marked = await _listing(milk)
        await _send(kanon, "milk", "done: vistos")
        await _settle(lambda: _agent_row(srv, "kanon")["last_spoke_at"] is not None)
        cleared = await _listing(milk)
        await kanon.close()
        await milk.close()

        by_name = {s["name"]: s for s in marked["sessions"]}
        assert by_name["kanon"].get("unanswered") == 2
        assert "unanswered" not in by_name["milk"]
        assert marked["partial"] is False
        assert [s for s in cleared["sessions"] if "unanswered" in s] == []

    async def test_a_broadcast_and_a_queued_send_count_as_speaking(self, buses):
        srv, port, token = await buses()
        milk, _, _ = await _agent(port, token, "milk")
        kanon, _, _ = await _agent(port, token, "kanon")
        await kanon.close()
        await _gone(srv, "kanon")
        assert _agent_row(srv, "milk")["last_spoke_at"] is None
        await milk.send(json.dumps({"op": "send", "to": "kanon", "text": "en cola"}))
        await _next(milk, "queued")
        queued_at = _agent_row(srv, "milk")["last_spoke_at"]
        await milk.send(json.dumps({"op": "broadcast", "text": "a todos"}))
        await _settle(lambda: _agent_row(srv, "milk")["last_spoke_at"] != queued_at)
        broadcast_at = _agent_row(srv, "milk")["last_spoke_at"]
        await milk.close()

        assert queued_at is not None
        assert broadcast_at > queued_at


class TestListCommand:
    async def _run(self, buses, monkeypatch, capsys, drive, **env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        srv, port, token = await buses()
        nonce, sid = uuid.uuid4().hex, str(uuid.uuid4())
        listener = await websockets.connect(f"ws://127.0.0.1:{port}/")
        await listener.send(json.dumps({
            "op": "hello", "session_id": sid, "name": "milk", "label": "claude",
            "nonce": nonce, "cwd": "/tmp", "pid": 1, "role": "agent", "token": token,
        }))
        await listener.recv()
        await drive(srv, port, token, listener)
        state = {"session_id": sid, "nonce": nonce, "token": token,
                 "host": "127.0.0.1", "port": port}
        monkeypatch.setattr(discover, "find_listener_state_with_path", lambda: (state, None))
        monkeypatch.setattr(shared, "verify_server_identity", lambda h, p: True)
        capsys.readouterr()
        args = argparse.Namespace()
        args.self = False
        code = await list_cli._run(args)
        await listener.close()
        out = capsys.readouterr()
        names = [line.split()[0] for line in out.out.splitlines()]
        return code, names, [line for line in out.err.splitlines() if line[:3] in ("PAR", "SIN")]

    async def test_a_whole_listing_exits_zero_and_warns_nothing(
        self, buses, monkeypatch, capsys,
    ):
        async def nothing(*_):
            return None

        assert await self._run(buses, monkeypatch, capsys, nothing) == (0, ["NAME", "milk"], [])

    async def test_a_missing_agent_exits_three_without_touching_the_table(
        self, buses, monkeypatch, capsys,
    ):
        async def drop_kanon(srv, port, token, _):
            ws, _, _ = await _agent(port, token, "kanon")
            await ws.close()
            await _gone(srv, "kanon")

        code, names, warnings = await self._run(buses, monkeypatch, capsys, drop_kanon)

        assert (code, names) == (3, ["NAME", "milk"])
        assert len(warnings) == 1
        assert warnings[0].startswith("PARCIAL: faltan kanon (dropped, ")

    async def test_a_young_server_exits_three(self, buses, monkeypatch, capsys):
        async def nothing(*_):
            return None

        result = await self._run(
            buses, monkeypatch, capsys, nothing, INTERAGENTS_LIST_WARMUP_SECONDS="30",
        )

        assert result == (
            3, ["NAME", "milk"],
            ["PARCIAL: el servidor acaba de arrancar; pueden faltar agentes"],
        )

    def test_an_unread_agent_is_named_with_its_numbers(self):
        since = (datetime.now(tz=timezone.utc) - timedelta(minutes=45)).isoformat()

        lines = list_cli._warnings({"sessions": [
            {"name": "kanon", "unanswered": 7, "unanswered_since": since},
            {"name": "milk"},
        ]})

        assert lines == [
            "SIN LEER: kanon tiene 7 mensajes sin responder desde hace 45m "
            "y no ha enviado nada desde entonces"
        ]

    def test_a_server_that_predates_the_fields_reads_as_before(self):
        assert list_cli._warnings({"sessions": [{"name": "milk"}]}) == []


class TestStoreFailures:
    """The bus keeps working when what it records about agents cannot be written."""

    async def test_joining_speaking_listing_and_leaving_survive_a_failing_store(
        self, buses, monkeypatch, caplog,
    ):
        hook = Recorder()
        srv, port, token = await buses(observers=(hook,))

        def broken(**_):
            raise OSError("disk gone")

        for method in ("agent_joined", "agent_left", "agent_spoke", "unanswered_for_agent"):
            monkeypatch.setattr(srv._store, method, broken)

        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            milk, _, _ = await _agent(port, token, "milk")
            kanon, sid, welcome = await _agent(port, token, "kanon")
            await _settle(lambda: len(hook.events) == 2)
            assert [(e.kind, e.name) for e in hook.events] == [
                ("connected", "milk"), ("connected", "kanon"),
            ]
            await _send(milk, "kanon", "hola")
            received = await _next(kanon, "msg")
            listing = await _listing(milk)
            await kanon.close()
            await _settle(lambda: len(hook.events) == 3)
            short = await _listing(milk)
            await milk.close()

        assert (welcome["op"], received["text"]) == ("welcome", "hola")
        assert [s for s in listing["sessions"] if "unanswered" in s] == []
        assert hook.seen()[2] == ("left", "kanon", sid, "dropped")
        assert _missing(short) == [("kanon", "dropped")]
        assert "sqlite agent persistence failed: disk gone" in caplog.text
        assert "sqlite unanswered lookup failed: disk gone" in caplog.text

    async def test_a_roster_that_cannot_be_restored_does_not_stop_the_start(
        self, buses, monkeypatch, caplog,
    ):
        def broken(*_, **__):
            raise OSError("disk gone")

        monkeypatch.setattr(storage.SqliteMessageStore, "close_orphaned_agents", broken)
        with caplog.at_level(logging.WARNING, logger="interagents.server"):
            srv, port, token = await buses()
        milk, _, welcome = await _agent(port, token, "milk")
        await milk.close()

        assert welcome["op"] == "welcome"
        assert "sqlite roster restore failed: disk gone" in caplog.text
