"""The storage port: adapter conformance, the composition root, and the server
talking to nothing but the port."""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid

import pytest
import websockets

from bin import bootstrap, policy, ports, shared, storage
from bin.ports import MessageStore, StoreConfigError
from bin.server import Server
from tests.waiting import wait_until_async

pytestmark = pytest.mark.usefixtures("no_direct_ttl")

NOW = "2026-11-02T12:00:00+00:00"
EARLIER = "2026-11-02T10:00:00+00:00"
LATER = "2026-11-02T13:00:00+00:00"
PORT_METHODS = sorted(
    name for name, member in vars(MessageStore).items()
    if callable(member) and not name.startswith("_")
)


@pytest.fixture
def sqlite_store(tmp_data_dir):
    store = storage.SqliteMessageStore.open(tmp_data_dir / "interagents.sqlite3")
    yield store
    store.close()


STORE_FIXTURES = ["sqlite_store"]


@pytest.fixture(params=STORE_FIXTURES)
def store(request) -> MessageStore:
    """Every adapter runs the same contract below; a new adapter adds its fixture name."""
    return request.getfixturevalue(request.param)


def _session(store, session_id, name, *, label="claude", at=EARLIER):
    store.upsert_session(
        session_id=session_id, name=name, label=label, cwd="/tmp", pid=1,
        connected_at=at, last_seen_at=at,
    )


def _direct(store, message_id, *, session="luffy-old", to_name="luffy",
            kind="direct", created_at=EARLIER, expires_at=None):
    store.store_message(
        message_id=message_id, kind=kind, from_session_id="milk-1", from_name="milk",
        from_agent="claude", text=f"text {message_id}", created_at=created_at,
        recipients=[session], to_session_id=session, to_name=to_name, expires_at=expires_at,
    )


class TestAdapterConformance:
    def test_the_port_lists_the_methods_the_server_needs(self):
        assert PORT_METHODS == [
            "ack_delivery", "agent_joined", "agent_left", "agent_spoke", "agents_last_seen",
            "apply_reply_disposition", "backfill_inbox", "catch_up_broadcasts", "close",
            "close_orphaned_agents", "count_pending_deliveries", "departed_agents", "ended_agents", "expire_undelivered",
            "expired_unnotified", "export_state",
            "get_message", "inbox_for_name", "latest_session_for_name", "mark_delivered",
            "mark_disposition", "mark_expired_notified", "mark_read", "mark_session_disconnected", "mark_session_ended",
            "mark_stale_sessions",
            "past_ttl_owed", "pending_inbox", "pending_replay_for_agent",
            "purge_events_older_than", "purge_older_than", "purge_pending_deliveries",
            "recent_events", "record_event", "retention_settings", "size_bytes",
            "store_message", "touch_session", "unanswered_for_agent", "undelivered_by_name",
            "upsert_session",
            "vacuum",
        ]

    @pytest.mark.parametrize("method", PORT_METHODS)
    def test_adapter_signature_matches_the_port(self, method):
        port_params = inspect.signature(getattr(MessageStore, method)).parameters
        adapter_params = inspect.signature(getattr(storage.SqliteMessageStore, method)).parameters

        assert list(adapter_params) == list(port_params)
        for name, expected in port_params.items():
            assert adapter_params[name].kind == expected.kind, name
            assert adapter_params[name].default == expected.default, name


class TestStoreContract:
    def test_direct_message_is_owed_until_it_is_received(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "m1")

        owed = store.pending_replay_for_agent(name="luffy", session_id="luffy-old", now=NOW)
        assert [row["id"] for row in owed] == ["m1"]
        assert type(owed[0]) is dict
        assert owed[0]["text"] == "text m1"
        assert owed[0]["from_name"] == "milk"
        assert store.mark_delivered(message_id="m1", session_id="luffy-old", delivered_at=NOW) is True
        assert store.pending_replay_for_agent(name="luffy", session_id="luffy-old", now=NOW) == []

    def test_marking_a_delivery_that_does_not_exist_reports_false(self, store):
        assert store.mark_delivered(message_id="ghost", session_id="nobody", delivered_at=NOW) is False
        assert store.mark_read(message_id="ghost", session_id="nobody", read_at=NOW) is False

    def test_read_closes_the_delivery_like_delivered_does(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "m1")

        assert store.mark_read(message_id="m1", session_id="luffy-old", read_at=NOW) is True
        assert store.pending_replay_for_agent(name="luffy", session_id="luffy-old", now=NOW) == []

    def test_limit_and_since_bound_the_replay(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "old", created_at="2026-10-01T00:00:00+00:00")
        _direct(store, "a", created_at=EARLIER)
        _direct(store, "b", created_at=NOW)

        bounded = store.pending_replay_for_agent(name="luffy", session_id="luffy-old", now=NOW, since=EARLIER)
        limited = store.pending_replay_for_agent(name="luffy", session_id="luffy-old", now=NOW, limit=1)

        assert [row["id"] for row in bounded] == ["a", "b"]
        assert [row["id"] for row in limited] == ["old"]

    def test_latest_session_for_a_name(self, store):
        _session(store, "luffy-1", "luffy", at=EARLIER)
        _session(store, "luffy-2", "luffy", at=NOW)

        assert store.latest_session_for_name(name="luffy") == "luffy-2"
        assert store.latest_session_for_name(name="zoro") is None

    def test_a_message_is_owed_to_the_name_whichever_session_it_was_stored_for(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "m1")
        _session(store, "luffy-new", "luffy", at=NOW)

        owed = store.pending_replay_for_agent(
            name="luffy", session_id="luffy-new", now=NOW, since=EARLIER,
        )

        assert [row["id"] for row in owed] == ["m1"]

    def test_catch_up_broadcasts_attaches_recent_broadcasts(self, store):
        _session(store, "luffy-1", "luffy")
        store.store_message(
            message_id="b1", kind="broadcast", from_session_id="milk-1", from_name="milk",
            from_agent="claude", text="all hands", created_at=NOW, recipients=[],
        )

        assert store.catch_up_broadcasts(session_id="luffy-1", since=EARLIER) == 1

    def test_expired_pulse_is_closed_with_its_reason(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "p1", kind="queued", expires_at=EARLIER)

        assert store.expire_undelivered(now=NOW) == ["p1"]
        assert store.expire_undelivered(now=NOW) == []
        assert store.pending_replay_for_agent(name="luffy", session_id="luffy-old", now=NOW) == []

    def test_expire_undelivered_can_be_limited_to_one_name(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "p1", kind="queued", expires_at=EARLIER)

        assert store.expire_undelivered(now=NOW, name="zoro") == []
        assert store.expire_undelivered(now=NOW, name="luffy") == ["p1"]

    def test_session_liveness(self, store):
        _session(store, "luffy-1", "luffy", at=EARLIER)

        assert store.touch_session(session_id="luffy-1", seen_at=NOW) is True
        assert store.touch_session(session_id="ghost", seen_at=NOW) is False
        store.mark_session_disconnected(session_id="luffy-1", disconnected_at=LATER)
        assert store.mark_stale_sessions(checked_at=LATER, grace_seconds=1) == 0

    def test_a_sweep_of_an_empty_store_removes_nothing(self, store):
        assert store.purge_older_than(days=1, limit=10).deleted == 0

    def test_a_reply_prefix_closes_the_original_message(self, store):
        _session(store, "luffy-old", "luffy")
        _direct(store, "m1")
        store.mark_read(message_id="m1", session_id="luffy-old", read_at=EARLIER)

        disposition = store.apply_reply_disposition(
            original_message_id="m1", replying_session_id="luffy-old",
            reply_message_id="r1", reply_text="done: shipped", changed_at=NOW,
        )
        unrelated = store.apply_reply_disposition(
            original_message_id="m1", replying_session_id="luffy-old",
            reply_message_id="r2", reply_text="hello", changed_at=NOW,
        )

        assert disposition == "replied"
        assert unrelated is None


class TestSqliteAdapterBinding:
    def test_open_creates_the_database_and_close_releases_it(self, tmp_data_dir):
        path = tmp_data_dir / "interagents.sqlite3"

        opened = storage.SqliteMessageStore.open(path)
        opened.close()

        assert path.exists()
        with pytest.raises(Exception, match="closed database"):
            opened.connection.execute("select 1")

    def test_open_without_a_path_uses_the_data_dir(self, tmp_data_dir):
        opened = storage.SqliteMessageStore.open()
        opened.close()

        assert storage.db_path().exists()


class TestCompositionRoot:
    def test_sqlite_is_the_default_store(self, monkeypatch):
        monkeypatch.delenv(bootstrap.STORE_ENV, raising=False)

        assert bootstrap.store_kind() == "sqlite"

    @pytest.mark.parametrize("raw", ["sqlite", " SQLite ", "", "   "])
    def test_sqlite_is_accepted_in_any_spelling_and_blank_means_default(self, monkeypatch, raw):
        monkeypatch.setenv(bootstrap.STORE_ENV, raw)

        assert bootstrap.store_kind() == "sqlite"

    @pytest.mark.parametrize("raw", ["api", "postgres", "sqlite3"])
    def test_a_store_this_build_cannot_serve_is_an_explicit_error(self, monkeypatch, raw):
        monkeypatch.setenv(bootstrap.STORE_ENV, raw)

        with pytest.raises(StoreConfigError) as error:
            bootstrap.store_kind()

        assert str(error.value) == (
            f"INTERAGENTS_STORE={raw!r} is not supported (supported: sqlite)"
        )

    def test_open_store_returns_the_sqlite_adapter(self, tmp_data_dir, monkeypatch):
        monkeypatch.delenv(bootstrap.STORE_ENV, raising=False)

        opened = bootstrap.open_store()
        try:
            assert isinstance(opened, storage.SqliteMessageStore)
            assert storage.db_path().exists()
        finally:
            opened.close()

    def test_open_store_does_not_fall_back_when_the_kind_is_unsupported(self, tmp_data_dir, monkeypatch):
        monkeypatch.setenv(bootstrap.STORE_ENV, "api")

        with pytest.raises(StoreConfigError):
            bootstrap.open_store()

        assert not storage.db_path().exists()

    def test_the_sqlite_kill_switch_still_applies_through_the_port(self, tmp_data_dir, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_SQLITE_ENABLED", "false")

        with pytest.raises(RuntimeError, match="disabled by INTERAGENTS_SQLITE_ENABLED"):
            bootstrap.open_store()

    def test_sqlite_is_the_only_registered_adapter_and_config_errors_are_value_errors(self):
        assert sorted(bootstrap.ADAPTERS) == ["sqlite"]
        assert issubclass(ports.StoreConfigError, ValueError)


class RecordingStore:
    """In-memory store that answers like an empty one and records each port call."""

    DEFAULTS = {
        "mark_stale_sessions": 0,
        "retention_settings": ports.RetentionSettings(days=60, batch_limit=5000),
        "expire_undelivered": [], "touch_session": True, "catch_up_broadcasts": 0,
        "backfill_inbox": 0, "latest_session_for_name": None,
        "pending_replay_for_agent": [], "mark_delivered": True, "mark_read": True,
        "apply_reply_disposition": None,
    }

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def close(self):
        self.closed = True

    def __getattr__(self, name):
        if name not in PORT_METHODS:
            raise AttributeError(f"the server used '{name}', which is not in the storage port")

        def call(**kwargs):
            self.calls.append((name, kwargs))
            return self.DEFAULTS.get(name)
        return call

    def named(self, method):
        return [kwargs for name, kwargs in self.calls if name == method]


@pytest.fixture
async def bus_on_fake_store(tmp_data_dir, free_port, monkeypatch):
    fake = RecordingStore()
    monkeypatch.setattr(bootstrap, "open_store", lambda: fake)
    shared.secure_dir(tmp_data_dir)
    token = shared.ensure_token(shared.token_path())
    srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
    task = asyncio.create_task(srv.serve())
    await srv.wait_ready()
    yield fake, free_port, token
    srv.stop()
    await asyncio.wait_for(task, timeout=2.0)


async def _agent(port, token, name, label):
    ws = await websockets.connect(f"ws://127.0.0.1:{port}/", max_size=shared.WS_FRAME_CAP)
    sid = str(uuid.uuid4())
    await ws.send(json.dumps({
        "op": "hello", "session_id": sid, "name": name, "label": label,
        "nonce": uuid.uuid4().hex, "cwd": "/tmp", "pid": 1,
        "role": shared.Role.AGENT.value, "token": token,
    }))
    assert json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))["op"] == "welcome"
    return ws, sid


async def _frame(ws, op):
    while True:
        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
        if frame.get("op") == op:
            return frame


class TestServerUsesOnlyThePort:
    @pytest.mark.parametrize("label, received_as", [
        ("claude", "mark_read"),
        ("codex", "mark_delivered"),
    ])
    async def test_a_direct_message_is_stored_and_marked_through_the_port(
        self, bus_on_fake_store, label, received_as,
    ):
        fake, port, token = bus_on_fake_store
        sender, _ = await _agent(port, token, "milk", "claude")
        receiver, receiver_sid = await _agent(port, token, "luffy", label)
        await sender.send(json.dumps({"op": "send", "to": "luffy", "text": "hi"}))
        pushed = await _frame(receiver, "msg")
        # The bus marks after pushing: the receiver can see the frame first.
        await wait_until_async(lambda: fake.named(received_as), f"{received_as} was not called")
        await sender.close()
        await receiver.close()

        stored = fake.named("store_message")
        assert [(call["message_id"], call["kind"], call["from_name"], call["from_agent"],
                 call["recipients"], call["text"]) for call in stored] == [
            (pushed["msg_id"], "direct", "milk", "claude", [receiver_sid], "hi"),
        ]
        marked = {name: [call["message_id"] for call in fake.named(name)]
                  for name in ("mark_read", "mark_delivered")}
        other = "mark_delivered" if received_as == "mark_read" else "mark_read"
        assert marked[received_as] == [pushed["msg_id"]]
        assert marked[other] == []
        assert sorted(call["name"] for call in fake.named("upsert_session")) == ["luffy", "milk"]
        assert fake.named("mark_stale_sessions")[0]["grace_seconds"] == shared.PONG_TIMEOUT_S
        assert not storage.db_path().exists()

    async def test_the_store_is_closed_when_the_server_stops(self, tmp_data_dir, free_port, monkeypatch):
        fake = RecordingStore()
        monkeypatch.setattr(bootstrap, "open_store", lambda: fake)
        shared.secure_dir(tmp_data_dir)
        shared.ensure_token(shared.token_path())
        srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
        task = asyncio.create_task(srv.serve())
        await srv.wait_ready()
        srv.stop()
        await asyncio.wait_for(task, timeout=2.0)

        assert fake.closed is True

    async def test_a_misconfigured_store_stops_the_server_instead_of_disabling_persistence(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        monkeypatch.setenv(bootstrap.STORE_ENV, "api")
        shared.secure_dir(tmp_data_dir)
        shared.ensure_token(shared.token_path())
        srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)

        with pytest.raises(StoreConfigError, match="INTERAGENTS_STORE='api' is not supported"):
            await asyncio.wait_for(srv.serve(), timeout=2.0)

        assert srv._store is None
        assert not storage.db_path().exists()


class TestServerSettingsReachThePort:
    @staticmethod
    async def _run_server(tmp_data_dir, free_port, monkeypatch):
        fake = RecordingStore()
        monkeypatch.setattr(bootstrap, "open_store", lambda: fake)
        shared.secure_dir(tmp_data_dir)
        token = shared.ensure_token(shared.token_path())
        srv = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
        task = asyncio.create_task(srv.serve())
        await srv.wait_ready()
        return fake, srv, task, token

    async def test_nothing_is_purged_while_the_server_starts(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        fake, srv, task, _ = await self._run_server(tmp_data_dir, free_port, monkeypatch)
        srv.stop()
        await asyncio.wait_for(task, timeout=2.0)

        assert fake.named("purge_older_than") == []
        assert fake.named("purge_events_older_than") == []

    async def test_configured_broadcast_catch_up_runs_through_the_port_on_connect(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        monkeypatch.setenv("INTERAGENTS_BROADCAST_CATCHUP_SECONDS", "60")
        fake, srv, task, token = await self._run_server(tmp_data_dir, free_port, monkeypatch)
        ws, sid = await _agent(free_port, token, "luffy", "claude")
        await ws.close()
        srv.stop()
        await asyncio.wait_for(task, timeout=2.0)

        catch_ups = fake.named("catch_up_broadcasts")
        assert [call["session_id"] for call in catch_ups] == [sid]
        assert catch_ups[0]["since"] < fake.named("upsert_session")[0]["connected_at"]


@pytest.mark.parametrize("agent, strategy", [
    ("claude", "live_monitor"),
    ("codex", "pre_turn_hook"),
    ("kiro", "pre_turn_hook"),
    ("cursor", "pre_turn_hook"),
    ("windsurf", "pre_turn_hook"),
    ("opencode", "polling_only"),
    ("unknown", "polling_only"),
])
def test_how_each_agent_receives_is_decided_by_policy(agent, strategy):
    assert policy.receive_strategy_for(agent) == strategy
