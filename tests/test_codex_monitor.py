"""Delivery and failure semantics for the Codex adapter; no external services."""

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import importlib.util
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bin import storage
from tests.waiting import wait_until_async

ADAPTER = Path(__file__).resolve().parents[1] / "adapters/codex/monitor.py"
spec = importlib.util.spec_from_file_location("codex_monitor", ADAPTER)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


@pytest.fixture
def bridge(tmp_data_dir, tmp_path):
    journal = monitor.Journal(tmp_path / "journal.sqlite3", str(tmp_path))
    journal.set("thread_id", "thread-test")
    rpc = SimpleNamespace(run_turn=AsyncMock(return_value="Listo"))
    args = SimpleNamespace(name="codex-test", port=9474, allow_peer=[], turn_timeout=60)
    instance = monitor.Monitor(args, journal, rpc)
    yield instance
    instance.db.close()
    journal.db.close()


def incoming(bridge, text="Revisa el código", message_id="request-1"):
    storage.store_message(
        bridge.db, message_id=message_id, kind="direct", from_session_id="peer-id",
        from_name="milk", from_agent="claude", text=text,
        created_at=datetime.now(timezone.utc).isoformat(),
        recipients=[bridge.listener.session_id],
    )
    return storage.get_message(bridge.db, message_id=message_id)


@pytest.fixture
def persisted_send(monkeypatch, bridge):
    async def send(args):
        storage.store_message(
            bridge.db, message_id="response-1", kind="direct",
            from_session_id=bridge.listener.session_id, from_name="codex-test",
            from_agent="codex", text=args.text, created_at="2026-09-20",
            recipients=[args.to], in_reply_to_message_id=args.in_reply_to_message_id,
        )
        return 0
    sender = AsyncMock(side_effect=send)
    monkeypatch.setattr(monitor.send, "_run", sender)
    return sender


async def test_request_executes_once_and_reply_is_correlated(bridge, persisted_send):
    row = incoming(bridge)
    await bridge.process(row)
    await bridge.process(row)
    bridge.rpc.run_turn.assert_awaited_once()
    sent = persisted_send.call_args.args[0]
    assert (sent.to, sent.in_reply_to_message_id, sent.text) == ("milk", "request-1", "answer: [reply-to:request-1] Listo"), "Reply must return to the asking agent and request"
    assert bridge.journal.job(row["id"])["status"] == "done", "Only acknowledged replies complete the job"


@pytest.mark.parametrize("text", ["done: listo", "status: trabajando", " ANSWER: listo"])
async def test_informational_messages_do_not_trigger_reply_loops(bridge, text):
    row = incoming(bridge, text)
    await bridge.process(row)
    bridge.rpc.run_turn.assert_not_awaited()
    disposition = bridge.db.execute("select disposition from message_deliveries").fetchone()[0]
    assert disposition == "skipped", "Informational delivery must be consumed without generating a turn"


async def test_non_allowlisted_sender_is_skipped(bridge):
    bridge.args.allow_peer = ["vegeta"]
    await bridge.process(incoming(bridge))
    bridge.rpc.run_turn.assert_not_awaited()


async def test_unconfirmed_send_stays_in_outbox_without_reexecution(bridge, monkeypatch):
    sender = AsyncMock(return_value=0)
    monkeypatch.setattr(monitor.send, "_run", sender)
    row = incoming(bridge)
    await bridge.process(row)
    await bridge.process(row)
    bridge.rpc.run_turn.assert_awaited_once()
    assert bridge.journal.job(row["id"])["status"] == "reply", "Silence from the bus is not a delivery acknowledgement"


async def test_restart_after_send_detects_existing_reply(bridge, persisted_send):
    row = incoming(bridge)
    await bridge.process(row)
    bridge.journal.save(row["id"], "reply", "answer: [reply-to:request-1] Listo")
    await bridge.process(row)
    persisted_send.assert_awaited_once()


@pytest.mark.parametrize("failure", [RuntimeError("disconnected"), asyncio.TimeoutError()])
async def test_execution_failure_is_not_retried(bridge, failure):
    bridge.rpc.run_turn.side_effect = failure
    row = incoming(bridge)
    with pytest.raises(RuntimeError, match="reply saved"):
        await bridge.process(row)
    assert bridge.journal.job(row["id"])["status"] == "reply", "Failure must leave a durable response instead of retrying the task"


def test_restart_preserves_identity_and_quarantines_uncertain_execution(tmp_path):
    path = tmp_path / "journal.sqlite3"
    journal = monitor.Journal(path, str(tmp_path))
    identity = journal.get("session_id")
    journal.save("interrupted", "running")
    journal.db.close()
    restarted = monitor.Journal(path, str(tmp_path))
    try:
        assert restarted.get("session_id") == identity, "Reconnect must retain destination identity"
        assert restarted.job("interrupted")["status"] == "reply", "An uncertain execution must not run twice"
        assert path.stat().st_mode & 0o777 == 0o600, "Journal contains private state"
    finally:
        restarted.db.close()


def test_monitor_name_cannot_switch_workspace(tmp_path):
    path = tmp_path / "journal.sqlite3"
    monitor.Journal(path, "first").db.close()
    with pytest.raises(ValueError, match="another cwd"):
        monitor.Journal(path, "second")


@pytest.mark.parametrize("method,result", [
    ("item/commandExecution/requestApproval", {"decision": "decline"}),
    ("item/fileChange/requestApproval", {"decision": "decline"}),
    ("item/permissions/requestApproval", {"permissions": {}, "scope": "turn"}),
    ("item/tool/requestUserInput", {"answers": {}}),
    ("mcpServer/elicitation/request", {"action": "decline"}),
])
async def test_interactive_requests_never_auto_approve(method, result):
    rpc = monitor.CodexRPC()
    rpc.write = AsyncMock()
    await rpc.dispatch({"id": "approval", "method": method})
    rpc.write.assert_awaited_once_with({"id": "approval", "result": result})
    assert rpc.blocked, "Caller must be informed that interaction was required"


async def test_unknown_server_request_returns_protocol_error():
    rpc = monitor.CodexRPC()
    rpc.write = AsyncMock()
    await rpc.dispatch({"id": "unknown", "method": "unsupported"})
    assert rpc.write.call_args.args[0]["error"]["code"] == -32601, "Unsupported requests must not hang the server"


@pytest.mark.parametrize("response,expected,outcome", [
    ({"result": {"thread": {"id": "thread"}}}, {"thread": {"id": "thread"}}, nullcontext()),
    ({"error": {"message": "private detail"}}, None, pytest.raises(RuntimeError, match="^app-server rejected request$")),
])
async def test_rpc_correlates_responses_without_leaking_errors(response, expected, outcome):
    rpc = monitor.CodexRPC()
    future = asyncio.get_running_loop().create_future()
    rpc.pending[1] = future
    await rpc.dispatch({"id": 1, **response})
    with outcome:
        assert await future == expected, "Request must receive its own response"


async def test_turn_filters_other_threads_and_returns_final_answer():
    rpc = monitor.CodexRPC()
    rpc.request = AsyncMock(return_value={"turn": {"id": "turn"}})
    for thread, phase, text in [("other", "final_answer", "wrong"), ("thread", "commentary", "working"), ("thread", "final_answer", "result")]:
        await rpc.dispatch({"method": "item/completed", "params": {
            "threadId": thread, "turnId": "turn", "item": {"type": "agentMessage", "phase": phase, "text": text},
        }})
    await rpc.dispatch({"method": "turn/completed", "params": {
        "threadId": "thread", "turn": {"id": "turn", "status": "completed"},
    }})
    assert await rpc.run_turn("thread", "request") == "result", "Only the matching turn's final response should be sent"


async def test_disconnected_server_ends_waiting_turn():
    rpc = monitor.CodexRPC()
    rpc.request = AsyncMock(return_value={"turn": {"id": "turn"}})
    await rpc.events.put({"method": "bridge/disconnected"})
    with pytest.raises(RuntimeError, match="disconnected"):
        await rpc.run_turn("thread", "request")


async def test_legacy_bus_payload_is_persisted_without_sqlite(bridge):
    await bridge.receive({"msg_id": "old-bus", "from": "peer-id", "from_name": "milk",
                          "text": "original request", "ts": "2026-09-20"})
    row = storage.get_message(bridge.db, message_id="old-bus")
    assert row["text"] == "original request", "The adapter must persist legacy websocket messages itself"
    assert bridge.wakeup.is_set(), "Message receipt must wake the worker"


def test_legacy_log_recovers_direct_messages_and_confirms_reply(bridge):
    import json
    path = monitor.shared.messages_log_path()
    request = {"msg_id": "old-request", "from": "peer-id", "from_name": "milk",
               "text": "request", "ts": "2026-09-20", "to_session_id": bridge.listener.session_id}
    reply = "answer: [reply-to:old-request] listo"
    response = {"from": bridge.listener.session_id, "to_session_id": "peer-id", "text": reply}
    path.write_text(json.dumps(request) + "\n" + json.dumps(response) + "\n")
    bridge.recover_log()
    row = storage.get_message(bridge.db, message_id="old-request")
    assert bridge.acknowledged(row, reply), "Legacy JSONL confirms a uniquely correlated response"


def test_log_recovery_ignores_other_recipients(bridge):
    import json
    monitor.shared.messages_log_path().write_text(json.dumps({"to_session_id": "someone-else"}) + "\n")
    bridge.recover_log()
    assert bridge.db.execute("select count(*) from messages").fetchone()[0] == 0, "Recovery must not consume another session's messages"


async def test_empty_unpersisted_thread_can_be_recreated(bridge):
    bridge.args.cwd = bridge.journal.get("cwd")
    bridge.rpc.request = AsyncMock(side_effect=[RuntimeError("not persisted"), {"thread": {"id": "replacement"}}])
    await bridge.initialize_thread()
    assert bridge.journal.get("thread_id") == "replacement", "A never-used thread can be replaced after restart"
    assert bridge.rpc.request.call_args.args[0] == "thread/start", "Replacement must create a fresh dedicated thread"


async def test_thread_with_prior_work_is_not_silently_replaced(bridge):
    bridge.args.cwd = bridge.journal.get("cwd")
    bridge.journal.save("previous", "done")
    bridge.rpc.request = AsyncMock(side_effect=RuntimeError("resume rejected"))
    with pytest.raises(RuntimeError, match="resume rejected"):
        await bridge.initialize_thread()
    bridge.rpc.request.assert_awaited_once()


async def test_the_log_is_checked_again_and_again(bridge, monkeypatch):
    monkeypatch.setattr(monitor.logrotate, "CHECK_SECONDS", 0)
    checks = []
    task = asyncio.create_task(bridge.rotate_log(SimpleNamespace(check=lambda: checks.append(1))))

    await wait_until_async(lambda: len(checks) >= 3, "the log was not checked three times")
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()


async def test_the_service_rotates_its_own_log_while_it_runs_and_no_longer(
        tmp_data_dir, tmp_path, monkeypatch):
    seen = SimpleNamespace(paths=[], checks=0, tasks=[])

    class _Rotator:
        def __init__(self, path):
            seen.paths.append(path)

        def check(self):
            seen.checks += 1
            seen.tasks.append(asyncio.current_task())

    async def _until_checked(self):
        await wait_until_async(lambda: seen.checks, "the log was never checked")

    monkeypatch.setattr(monitor.logrotate, "LogRotator", _Rotator)
    monkeypatch.setattr(monitor.Monitor, "run", _until_checked)
    journal = monitor.Journal(tmp_path / "journal.sqlite3", str(tmp_path))
    args = SimpleNamespace(name="codex-test", port=9474, codex="codex", allow_peer=[],
                           turn_timeout=60)

    await monitor.serve(args, journal)
    await asyncio.gather(*seen.tasks, return_exceptions=True)
    journal.db.close()

    assert seen.paths == [monitor.monitor_dir("codex-test") / "monitor.log"]
    assert seen.tasks[0].cancelled()


def test_status_reports_the_size_of_the_log(tmp_data_dir, tmp_path, monkeypatch, capsys):
    log = monitor.monitor_dir("codex-test") / "monitor.log"
    log.parent.mkdir(parents=True)
    log.write_text("one line\n")
    monkeypatch.setattr(monitor.sys, "argv", [
        "monitor.py", "--cwd", str(tmp_path), "--name", "codex-test", "--status"])

    monitor.main()

    assert capsys.readouterr().out.splitlines() == ["log_bytes=9", "not started"]


class _Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


@pytest.fixture
def clock(bridge):
    bridge.clock = _Clock()
    return bridge.clock


@pytest.fixture
def refusing_bus(monkeypatch):
    """A bus that turns every send down with `code`."""
    def _install(code):
        async def send(args):
            args.error_code = code
            return 1
        sender = AsyncMock(side_effect=send)
        monkeypatch.setattr(monitor.send, "_run", sender)
        return sender
    return _install


async def test_the_reply_is_addressed_to_the_senders_name(bridge, persisted_send):
    await bridge.process(incoming(bridge))

    assert persisted_send.call_args.args[0].to == "milk"


async def test_a_request_with_no_sender_name_falls_back_to_its_session(bridge, persisted_send):
    row = incoming(bridge)

    await bridge.process({**dict(row), "from_name": ""})

    assert persisted_send.call_args.args[0].to == "peer-id"


async def test_a_failed_reply_waits_longer_each_time_up_to_an_hour(bridge, refusing_bus, clock):
    sender = refusing_bus("rate_limited")
    row = incoming(bridge)
    await bridge.process(row)
    waits = []
    for _try in range(12):
        before, start = sender.await_count, clock.now
        for _step in range(1000):  # an hour is 720 steps
            clock.now += 5
            await bridge.process(row)
            if sender.await_count != before:
                break
        waits.append(clock.now - start)

    assert waits == [5, 10, 20, 40, 80, 160, 320, 640, 1280, 2560, 3600, 3600]
    assert bridge.journal.job(row["id"])["status"] == "reply", "A busy bus is not a lost name"


async def test_a_reply_nobody_is_due_to_get_yet_is_not_sent(bridge, refusing_bus, clock):
    sender = refusing_bus("unknown_peer")
    row = incoming(bridge)
    await bridge.process(row)
    clock.now += 4.9
    await bridge.process(row)

    assert sender.await_count == 1


@pytest.mark.parametrize("code", ["unknown_peer", "ambiguous"])
async def test_a_reply_to_a_name_nobody_has_ends_as_undeliverable(
        bridge, refusing_bus, clock, capsys, code):
    sender = refusing_bus(code)
    row = incoming(bridge)
    await bridge.process(row)
    states = []
    for _try in range(monitor.GIVE_UP_AFTER + 3):
        states.append(bridge.journal.job(row["id"])["status"])
        # Straight to the next try, well inside the reply's lifetime.
        clock.now = bridge.journal.db.execute("select next_at from retries").fetchone()[0]
        await bridge.process(row)

    assert sender.await_count == monitor.GIVE_UP_AFTER
    assert states.count("reply") == monitor.GIVE_UP_AFTER - 1
    bridge.rpc.run_turn.assert_awaited_once()
    job = bridge.journal.job(row["id"])
    assert (job["status"], job["reply"]) == ("undeliverable", "answer: [reply-to:request-1] Listo")
    delivery = bridge.db.execute(
        "select disposition, failure_reason from message_deliveries").fetchone()
    assert tuple(delivery) == ("failed", "no agent with the sender's name")
    assert capsys.readouterr().out.count("undeliverable msg=request-1") == 1


async def test_a_reply_whose_request_is_gone_ends_instead_of_waiting_for_ever(bridge, capsys):
    row = incoming(bridge)
    bridge.journal.save(row["id"], "reply", "answer: aún por enviar")
    bridge.journal.save("forgotten", "reply", "answer: tarde")

    waiting = bridge.unsent_replies(set())

    assert [r["id"] for r in waiting] == [row["id"]]
    assert bridge.journal.job("forgotten")["status"] == "undeliverable"
    assert "msg=forgotten: the request is no longer stored" in capsys.readouterr().out
    assert bridge.unsent_replies({row["id"]}) == []


async def test_a_pending_reply_is_sent_after_the_monitor_gets_a_new_session(bridge, persisted_send):
    # The request was delivered to the old session, so only the journal still knows it.
    row = incoming(bridge)
    bridge.journal.save(row["id"], "reply", "answer: pendiente")
    bridge.listener.session_id = "session-after-restart"
    bridge.listener._ever_connected = True

    working = asyncio.create_task(bridge.work())
    for _ in range(20):  # bounded turns of the loop, no clock involved
        await asyncio.sleep(0)
    working.cancel()

    assert [c.args[0].text for c in persisted_send.await_args_list] == [
        "answer: [reply-to:request-1] pendiente"]


def test_a_reply_keeps_the_date_it_was_first_produced(bridge):
    bridge.journal.stamp_reply("request-1", 100.0)
    bridge.journal.stamp_reply("request-1", 200.0)

    assert bridge.journal.made_at("request-1") == 100.0


async def test_a_date_without_zone_is_read_as_utc(bridge, persisted_send):
    # Read as local time it would look fresh on any machine behind UTC.
    row = incoming(bridge)
    bridge.journal.save(row["id"], "reply", "answer: vieja")
    old = datetime.now(timezone.utc) - timedelta(seconds=monitor.REPLY_EXPIRES_S + 60)

    await bridge.process({**dict(row), "created_at": old.replace(tzinfo=None).isoformat()})

    persisted_send.assert_not_awaited()


@pytest.mark.parametrize("age, sends, status", [
    (monitor.REPLY_EXPIRES_S - 1, 2, "reply"),
    (monitor.REPLY_EXPIRES_S, 1, "undeliverable"),
])
async def test_an_old_reply_is_closed_instead_of_sent(
        bridge, refusing_bus, clock, capsys, age, sends, status):
    sender = refusing_bus("rate_limited")
    row = incoming(bridge)
    produced = clock.now
    await bridge.process(row)
    clock.now = produced + age
    await bridge.process(row)

    assert (sender.await_count, bridge.journal.job(row["id"])["status"]) == (sends, status)
    assert ("reply older than 4 h" in capsys.readouterr().out) is (status == "undeliverable")


@pytest.mark.parametrize("created_at", ["2026-09-20T10:00:00+00:00", "2026-09-20"])
async def test_a_reply_stuck_since_before_replies_were_dated_is_never_sent(
        bridge, persisted_send, created_at):
    row = incoming(bridge)
    bridge.journal.save(row["id"], "reply", "answer: de hace semanas")

    await bridge.process({**dict(row), "created_at": created_at})

    persisted_send.assert_not_awaited()
    assert bridge.journal.job(row["id"])["status"] == "undeliverable"
    delivery = bridge.db.execute(
        "select disposition, failure_reason from message_deliveries").fetchone()
    assert tuple(delivery) == ("failed", "reply older than 4 h")


async def test_an_old_request_processed_now_still_gets_its_reply(bridge, persisted_send):
    row = incoming(bridge)

    await bridge.process({**dict(row), "created_at": "2026-09-20T10:00:00+00:00"})

    persisted_send.assert_awaited_once()
    assert bridge.journal.job(row["id"])["status"] == "done"


async def test_a_reply_already_sent_is_closed_as_done_however_old(bridge, persisted_send, clock):
    row = incoming(bridge)
    await bridge.process(row)
    bridge.journal.save(row["id"], "reply", "answer: [reply-to:request-1] Listo")
    clock.now += 10 * monitor.REPLY_EXPIRES_S

    await bridge.process(row)

    assert bridge.journal.job(row["id"])["status"] == "done"


@pytest.mark.parametrize("age_hours, journaled, runs", [(7, False, 0), (1, False, 1), (7, True, 1)])
async def test_a_request_nobody_started_on_within_the_limit_is_not_run(
    bridge, persisted_send, age_hours, journaled, runs,
):
    row = incoming(bridge)
    old = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    bridge.db.execute("update messages set created_at=? where id=?", (old.isoformat(), row["id"]))
    bridge.db.commit()
    if journaled:
        bridge.journal.save(row["id"], "reply", "answer: pendiente")
    bridge.listener._ever_connected = True
    processed = []

    async def process(found):
        processed.append(found["id"])

    bridge.process = process
    working = asyncio.create_task(bridge.work())
    for _ in range(20):  # bounded turns of the loop, no clock involved
        await asyncio.sleep(0)
    working.cancel()

    assert len(processed) == runs
    assert bridge.db.execute("select disposition from message_deliveries").fetchone()[0] == "none"
