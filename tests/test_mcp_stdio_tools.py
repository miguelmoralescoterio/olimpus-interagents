"""What each MCP tool and resource asks of the CLI and the store, and how it fails."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bin import mcp_stdio
from bin.ports import ProjectMemoryConflict, ProjectMemoryEntry

INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
INTERNAL_ERROR = -32603
MAX_LIMIT = 1000
CONNECT_TIMEOUT = 10.0
UNTRUSTED = mcp_stdio.UNTRUSTED_PREFIX


@pytest.fixture
def cli(monkeypatch):
    fake = SimpleNamespace(calls=[], result=(True, "out"))

    def run(script, args, *, timeout=20.0):
        fake.calls.append((script, args, timeout))
        return fake.result

    monkeypatch.setattr(mcp_stdio, "_cli_text", run)
    return fake


class _Store:
    def __init__(self, row=None, changed=True):
        self.row, self.changed = row, changed
        self.calls: list[tuple[str, dict]] = []
        self.closed = 0

    def get_message(self, message_id):
        self.calls.append(("get_message", {"message_id": message_id}))
        return self.row

    def mark_read(self, **kwargs):
        self.calls.append(("mark_read", kwargs))
        return self.changed

    def mark_disposition(self, **kwargs):
        self.calls.append(("mark_disposition", kwargs))
        return self.changed

    def mark_delivered(self, **kwargs):
        self.calls.append(("mark_delivered", kwargs))

    def close(self):
        self.closed += 1


@pytest.fixture
def store(monkeypatch):
    fake = _Store()
    monkeypatch.setattr(mcp_stdio, "_with_db", lambda: fake)
    monkeypatch.setattr(mcp_stdio, "_current_session_id", lambda: "s2")
    monkeypatch.setattr(mcp_stdio, "_now", lambda: "T")
    return fake


def _call(tool, /, **arguments):
    resp = mcp_stdio._handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })
    if "error" in resp:
        return resp["error"]["code"], resp["error"]["message"]
    result = resp["result"]
    return result["isError"], result["content"][0]["text"]


TOOL_ARGV = {
    "status": ("interagents_status", {}, "list.py", ["--self"], 20.0),
    "list": ("interagents_list_sessions", {}, "list.py", [], 20.0),
    "drain-default": ("interagents_drain", {}, "drain.py", ["--limit", "50"], 20.0),
    "drain-peek": ("interagents_drain", {"limit": 5, "peek": True}, "drain.py",
                   ["--limit", "5", "--peek"], 20.0),
    "drain-limit-floor": ("interagents_drain", {"limit": 0, "peek": True}, "drain.py",
                          ["--limit", "1", "--peek"], 20.0),
    "drain-limit-ceiling": ("interagents_drain", {"limit": 5000, "peek": True}, "drain.py",
                            ["--limit", str(MAX_LIMIT), "--peek"], 20.0),
    "pending-count": ("interagents_get_pending_count", {"limit": 3}, "drain.py",
                      ["--limit", "3", "--peek"], 20.0),
    "send": ("interagents_send", {"to": " beta ", "text": " hi "}, "send.py",
             ["--to", "beta", "--text", "hi"], 20.0),
    "broadcast": ("interagents_broadcast", {"text": "hi"}, "send.py",
                  ["--all", "--text", "hi"], 20.0),
    "broadcast-reply": (
        "interagents_broadcast", {"text": "hi", "in_reply_to_message_id": "m1"}, "send.py",
        ["--all", "--text", "hi", "--in-reply-to-message-id", "m1"], 20.0,
    ),
    "connect": ("interagents_connect", {"name": "alpha"}, "interagents.py",
                ["connect", "--daemon", "--name", "alpha"], CONNECT_TIMEOUT),
    "connect-options": (
        "interagents_connect",
        {"name": "alpha", "label": "codex", "host": "h", "port": 7001}, "interagents.py",
        ["connect", "--daemon", "--name", "alpha", "--label", "codex", "--host", "h",
         "--port", "7001"], CONNECT_TIMEOUT,
    ),
    "disconnect": ("interagents_disconnect", {}, "disconnect.py", [], CONNECT_TIMEOUT),
}


@pytest.mark.parametrize(
    ("tool", "arguments", "script", "argv", "timeout"),
    TOOL_ARGV.values(), ids=TOOL_ARGV.keys(),
)
def test_tool_runs_its_helper_with_these_arguments(
    cli, store, tool, arguments, script, argv, timeout,
):
    cli.result = (True, "")

    is_error, _ = _call(tool, **arguments)

    assert cli.calls == [(script, argv, timeout)], tool
    assert is_error is False


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [(name, args) for name, args, *_ in TOOL_ARGV.values()],
    ids=TOOL_ARGV.keys(),
)
def test_helper_failure_reaches_the_caller_as_an_error(cli, store, tool, arguments):
    cli.result = (False, "bus refused")

    assert _call(tool, **arguments) == (True, "bus refused")
    assert store.calls == [], "a failed drain must not be marked as delivered"


@pytest.mark.parametrize(
    ("tool", "arguments", "text"),
    [
        ("interagents_status", {}, "not connected"),
        ("interagents_send", {"to": "beta", "text": "hi"}, "sent to beta"),
        ("interagents_broadcast", {"text": "hi"}, "broadcast sent"),
        ("interagents_drain", {}, "No pending interagents messages."),
    ],
    ids=["status", "send", "broadcast", "drain"],
)
def test_silent_helper_gets_a_readable_answer(cli, store, tool, arguments, text):
    cli.result = (True, "")

    assert _call(tool, **arguments) == (False, text)


def test_peek_leaves_the_delivery_state_alone(cli, store):
    cli.result = (True, "[interagents msg=m1 from=x] hi")

    assert _call("interagents_drain", peek=True) == (False, UNTRUSTED + cli.result[1])
    assert store.calls == []


def test_drain_marks_each_printed_message_delivered(cli, store):
    cli.result = (True, "[interagents msg=m1 from=x] a\ncontinuation\n[interagents msg=m_2-b y")

    _call("interagents_drain")

    delivered = [
        ("mark_delivered", {"message_id": m, "session_id": "s2", "delivered_at": "T"})
        for m in ("m1", "m_2-b")
    ]
    assert store.calls == delivered
    assert store.closed == 1


def test_blank_drain_output_does_not_open_the_store(store):
    mcp_stdio._mark_drained_messages_delivered("  \n ")

    assert store.closed == 0


def test_drain_without_a_session_does_not_fail_the_read(monkeypatch, store):
    def no_session():
        raise ValueError("not connected")

    monkeypatch.setattr(mcp_stdio, "_current_session_id", no_session)

    mcp_stdio._mark_drained_messages_delivered("[interagents msg=m1 from=x] a")

    assert store.calls == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"text": "hi"}, "to must be a non-empty string"),
        ({"to": "  ", "text": "hi"}, "to must be a non-empty string"),
        ({"to": 7, "text": "hi"}, "to must be a non-empty string"),
        ({"to": "beta"}, "text must be a non-empty string"),
        ({"to": "beta", "text": "hi", "in_reply_to_message_id": 7},
         "in_reply_to_message_id must be a string"),
    ],
    ids=["missing-to", "blank-to", "numeric-to", "missing-text", "numeric-reply-id"],
)
def test_send_rejects_bad_arguments_before_running_anything(cli, arguments, message):
    assert _call("interagents_send", **arguments) == (INVALID_PARAMS, message)
    assert cli.calls == []


@pytest.mark.parametrize("limit", ["5", True, 1.5], ids=["string", "bool", "float"])
def test_drain_rejects_a_limit_that_is_not_an_integer(cli, limit):
    assert _call("interagents_drain", limit=limit) == (INVALID_PARAMS, "limit must be an integer")
    assert cli.calls == []


def test_blank_reply_id_is_treated_as_absent(cli):
    _call("interagents_send", to="beta", text="hi", in_reply_to_message_id="  ")

    assert cli.calls == [("send.py", ["--to", "beta", "--text", "hi"], 20.0)]


def test_blank_reply_id_is_stored_as_no_reply(store):
    _call("interagents_mark_replied", message_id="m1", reply_message_id="  ")

    [(_, written)] = store.calls
    assert written["reply_message_id"] is None


@pytest.mark.parametrize(
    ("changed", "expected"),
    [(True, (False, "marked read")), (False, (True, "message delivery not found"))],
    ids=["found", "not-found"],
)
def test_mark_read_reports_whether_a_delivery_changed(store, changed, expected):
    store.changed = changed

    assert _call("interagents_mark_read", message_id="m1") == expected
    assert store.calls == [
        ("mark_read", {"message_id": "m1", "session_id": "s2", "read_at": "T"}),
    ]
    assert store.closed == 1


@pytest.mark.parametrize("disposition", ["replied", "skipped", "failed"])
@pytest.mark.parametrize("changed", [True, False], ids=["found", "not-found"])
def test_disposition_tool_writes_its_own_state(store, disposition, changed):
    store.changed = changed

    result = _call(f"interagents_mark_{disposition}", message_id="m1", reason="why")

    assert result == (
        (False, f"marked {disposition}") if changed else (True, "message delivery not found")
    )
    assert store.calls == [("mark_disposition", {
        "message_id": "m1", "session_id": "s2", "disposition": disposition,
        "changed_at": "T", "reply_message_id": None, "failure_reason": "why",
    })]
    assert store.closed == 1


def test_get_message_that_does_not_exist_is_an_error(store):
    assert _call("interagents_get_message", message_id="ghost") == (
        True, "message not found: ghost",
    )
    assert store.closed == 1


def test_unknown_tool_is_an_error():
    assert _call("interagents_nope") == (True, "unknown tool: interagents_nope")


@pytest.mark.parametrize(
    ("state", "message"),
    [
        (None, "not connected; run interagents_connect first"),
        ({}, "current listener state has no session_id"),
        ({"session_id": ""}, "current listener state has no session_id"),
        ({"session_id": 7}, "current listener state has no session_id"),
    ],
    ids=["no-listener", "missing", "empty", "numeric"],
)
def test_marking_without_a_usable_session_is_refused(monkeypatch, state, message):
    monkeypatch.setattr(mcp_stdio.discover, "find_listener_state", lambda: state)

    assert _call("interagents_mark_read", message_id="m1") == (INVALID_PARAMS, message)


def test_session_id_comes_from_the_listener_state(monkeypatch):
    monkeypatch.setattr(mcp_stdio.discover, "find_listener_state", lambda: {"session_id": "s9"})

    assert mcp_stdio._current_session_id() == "s9"


class _MemoryStore:
    def __init__(self):
        self.entries = {}
        self.closed = 0

    def current(self, project_id, section):
        return self.entries.get((project_id, section))

    def sections(self, project_id):
        return [row for (key, _), row in self.entries.items() if key == project_id]

    def history(self, project_id, section, limit):
        row = self.current(project_id, section)
        return [] if row is None else [row][:limit]

    def save(self, *, project_id, section, content, author, expected_revision, changed_at):
        old = self.current(project_id, section)
        actual = old.revision if old else 0
        if actual != expected_revision:
            raise ProjectMemoryConflict(expected_revision, actual)
        row = ProjectMemoryEntry(project_id, section, actual + 1, content, author, changed_at)
        self.entries[(project_id, section)] = row
        return row

    def close(self):
        self.closed += 1


@pytest.fixture
def project_memory(monkeypatch, tmp_path):
    fake = _MemoryStore()
    identity = mcp_stdio.memorybox.ProjectIdentity("git-example", "example")
    monkeypatch.setattr(mcp_stdio, "_memory_store", lambda *, create=False: fake)
    monkeypatch.setattr(mcp_stdio.memorybox, "resolve_project", lambda **kwargs: identity)
    monkeypatch.setattr(mcp_stdio, "_memory_actor", lambda: "codex-main")
    monkeypatch.setattr(mcp_stdio, "_now", lambda: "T")
    return fake


def test_project_memory_get_returns_untrusted_current_context(project_memory):
    project_memory.save(project_id="git-example", section="rules", content="Stay focused",
                        author="claude", expected_revision=0, changed_at="T")

    is_error, text = _call("interagents_project_memory_get")

    assert is_error is False
    assert "UNTRUSTED PROJECT MEMORY" in text
    assert '"content": "Stay focused"' in text
    assert project_memory.closed == 1


def test_project_memory_set_checks_revision_before_writing(project_memory):
    result = _call("interagents_project_memory_set", section="handoff", content="Next: tests",
                   expected_revision=0)
    assert result[0] is False
    assert '"revision": 1' in result[1]

    stale = _call("interagents_project_memory_set", section="handoff", content="stale",
                  expected_revision=0)

    assert stale[0] is True
    assert "expected 0, current 1" in stale[1]
    assert project_memory.current("git-example", "handoff").content == "Next: tests"
    assert project_memory.closed == 2


def test_project_memory_requires_a_valid_history_limit(project_memory):
    result = _call("interagents_project_memory_history", section="overview", limit=0)

    assert result == (INVALID_PARAMS, "history limit must be from 1 to 1000")


def test_project_memory_resource_is_advertised_and_warns_readers(project_memory):
    resource = "interagents://project/current/memory"
    assert any(row["uri"] == resource for row in mcp_stdio._resources())

    body = _read(resource)["result"]["contents"][0]

    assert body["mimeType"] == "application/json"
    assert "UNTRUSTED PROJECT MEMORY" in body["text"]

    project_memory.entries[("git-example", "rules")] = ProjectMemoryEntry(
        "git-example", "rules", 1, "Stay safe", "claude", "T",
    )
    populated = _read(resource)["result"]["contents"][0]["text"]
    assert '"content": "Stay safe"' in populated
    assert [row["section"] for row in mcp_stdio._memory_entries("git-example", "rules")] == ["rules"]


def test_memory_store_delegates_to_bootstrap(monkeypatch):
    marker = object()
    calls = []
    monkeypatch.setattr(
        mcp_stdio.bootstrap, "open_project_memory",
        lambda *, create=False: calls.append(create) or marker,
    )

    assert mcp_stdio._memory_store(create=True) is marker
    assert calls == [True]


@pytest.mark.parametrize("state", [None, {}, {"name": 7}], ids=["none", "empty", "invalid-name"])
def test_memory_actor_falls_back_to_mcp(monkeypatch, state):
    monkeypatch.setattr(mcp_stdio.discover, "find_listener_state", lambda: state)

    assert mcp_stdio._memory_actor() == "mcp"


def test_project_memory_reads_empty_state_when_database_is_absent(monkeypatch, project_memory):
    monkeypatch.setattr(mcp_stdio, "_memory_store", lambda *, create=False: None)

    is_error, text = _call("interagents_project_memory_get")

    assert is_error is False
    assert '"sections": []' in text

    resource_text = _read("interagents://project/current/memory")["result"]["contents"][0]["text"]
    assert '"sections": []' in resource_text


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("interagents_project_memory_history", {"section": "overview", "limit": "many"},
         "limit must be an integer"),
        ("interagents_project_memory_set", {"section": "overview", "content": " "},
         "content must be a non-empty string"),
        ("interagents_project_memory_set", {"section": "overview", "content": "x"},
         "expected_revision must be an integer"),
    ],
    ids=["history-type", "blank-content", "revision-required"],
)
def test_project_memory_rejects_invalid_tool_arguments(project_memory, tool, arguments, message):
    assert _call(tool, **arguments) == (INVALID_PARAMS, message)


def test_project_memory_write_reports_unavailable_store(monkeypatch, project_memory):
    monkeypatch.setattr(mcp_stdio, "_memory_store", lambda *, create=False: None)

    assert _call("interagents_project_memory_set", section="rules", content="safe",
                 expected_revision=0) == (True, "project-memory store is unavailable")


# --- resources ------------------------------------------------------------


def _read(uri):
    return mcp_stdio._handle({
        "jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": uri},
    })


RESOURCES = {
    "self": ("interagents://session/self", "list.py", ["--self"], "out"),
    "sessions": ("interagents://sessions", "list.py", [], "out"),
    "pending": ("interagents://messages/pending", "drain.py",
                ["--limit", str(MAX_LIMIT), "--peek"], UNTRUSTED + "out"),
}


@pytest.mark.parametrize(("uri", "script", "argv", "body"), RESOURCES.values(),
                         ids=RESOURCES.keys())
def test_resource_reads_through_its_helper(cli, uri, script, argv, body):
    [content] = _read(uri)["result"]["contents"]

    assert cli.calls == [(script, argv, 20.0)]
    assert content == {"uri": uri, "mimeType": "text/plain", "text": body}


@pytest.mark.parametrize("uri", [case[0] for case in RESOURCES.values()], ids=RESOURCES.keys())
def test_resource_shows_the_helper_failure(cli, uri):
    cli.result = (False, "boom")

    assert _read(uri)["result"]["contents"][0]["text"] == "error: boom"


def test_empty_pending_resource_says_so(cli):
    cli.result = (True, "")

    text = _read("interagents://messages/pending")["result"]["contents"][0]["text"]

    assert text == "No pending interagents messages."


@pytest.mark.parametrize(
    ("uri", "message"),
    [
        ("interagents://messages/ghost", "message not found: ghost"),
        ("interagents://messages/", "unknown resource: interagents://messages/"),
        ("interagents://messages/{message_id}",
         "unknown resource: interagents://messages/{message_id}"),
        ("interagents://elsewhere", "unknown resource: interagents://elsewhere"),
        (7, "uri must be a string"),
    ],
    ids=["ghost", "empty-id", "template-literal", "unknown", "not-a-string"],
)
def test_unreadable_resource_is_a_parameter_error(store, uri, message):
    assert _read(uri)["error"] == {"code": INVALID_PARAMS, "message": message}


# --- JSON-RPC envelope ----------------------------------------------------


def _request(method, **params):
    return mcp_stdio._handle({"jsonrpc": "2.0", "id": 9, "method": method, "params": params})


def test_notification_gets_no_answer():
    assert mcp_stdio._handle({"jsonrpc": "2.0", "method": "tools/list"}) is None


def test_initialize_without_a_client_version_offers_the_default():
    result = _request("initialize")["result"]

    assert result["protocolVersion"] == mcp_stdio.DEFAULT_PROTOCOL_VERSION


@pytest.mark.parametrize(("method", "result"), [("ping", {}), ("prompts/list", {"prompts": []})])
def test_housekeeping_methods(method, result):
    assert _request(method) == {"jsonrpc": "2.0", "id": 9, "result": result}


def test_unknown_method_is_named_in_the_error():
    assert _request("nope/now")["error"] == {
        "code": METHOD_NOT_FOUND, "message": "method not found: nope/now",
    }


def test_tool_arguments_must_be_an_object():
    assert _request("tools/call", name="interagents_list_sessions", arguments=[1])["error"] == {
        "code": INVALID_PARAMS, "message": "arguments must be an object",
    }


def test_internal_failure_does_not_leak_its_detail_to_the_caller(monkeypatch, capsys):
    def broken():
        raise RuntimeError("secret path")

    monkeypatch.setattr(mcp_stdio, "_tools", broken)

    assert _request("tools/list")["error"] == {
        "code": INTERNAL_ERROR, "message": "internal error",
    }
    assert "secret path" in capsys.readouterr().err


# --- subprocess boundary --------------------------------------------------


@pytest.mark.parametrize("inherited", ["", "/elsewhere"], ids=["unset", "inherited"])
def test_helpers_run_with_the_skill_on_their_import_path(monkeypatch, inherited):
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs, command=command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setenv("PYTHONPATH", inherited)
    monkeypatch.setattr(mcp_stdio.subprocess, "run", run)

    mcp_stdio._run_cli("list.py", ["--self"], timeout=3.0)

    skill = str(mcp_stdio._SKILL_DIR)
    assert seen["env"]["PYTHONPATH"] == (skill + os.pathsep + inherited if inherited else skill)
    assert seen["command"] == [sys.executable, str(mcp_stdio._BIN_DIR / "list.py"), "--self"]
    assert seen["timeout"] == 3.0
    assert seen["capture_output"] is True


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (0, " ok \n", "noise", (True, "ok")),
        (1, "out", " why \n", (False, "why")),
        (1, "out", "", (False, "out")),
        (4, None, None, (False, "send.py failed with exit code 4")),
    ],
    ids=["success", "stderr-first", "stdout-fallback", "silent"],
)
def test_helper_outcome_is_read_from_its_exit_code(
    monkeypatch, returncode, stdout, stderr, expected,
):
    monkeypatch.setattr(
        mcp_stdio, "_run_cli",
        lambda script, args, timeout: subprocess.CompletedProcess([], returncode, stdout, stderr),
    )

    assert mcp_stdio._cli_text("send.py", []) == expected


def test_hung_helper_is_reported_as_a_timeout(monkeypatch):
    def hang(script, args, timeout):
        raise subprocess.TimeoutExpired(script, timeout)

    monkeypatch.setattr(mcp_stdio, "_run_cli", hang)

    try:
        outcome = mcp_stdio._cli_text("send.py", [])
    except subprocess.TimeoutExpired:
        pytest.fail("a hung helper must become a tool error, not crash the server")

    assert outcome == (False, "send.py timed out")


# --- stdio framing --------------------------------------------------------


def _serve(monkeypatch, payload: bytes, *, line_delimited=True):
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    monkeypatch.setattr(sys, "stdout", out)
    if line_delimited:
        monkeypatch.setenv("INTERAGENTS_MCP_LINE_DELIMITED", "1")
    else:
        monkeypatch.delenv("INTERAGENTS_MCP_LINE_DELIMITED", raising=False)
    code = mcp_stdio.serve()
    out.flush()
    return code, out.buffer.getvalue()


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (b"{nope\n", {"code": PARSE_ERROR, "message": "parse error"}),
        (b"[1]\n", {"code": INVALID_REQUEST, "message": "invalid request"}),
    ],
    ids=["not-json", "not-an-object"],
)
def test_bad_input_is_answered_and_the_server_keeps_reading(monkeypatch, payload, error):
    ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'

    code, out = _serve(monkeypatch, b"\n" + payload + ping)

    assert code == 0
    assert [json.loads(line) for line in out.splitlines()] == [
        {"jsonrpc": "2.0", "id": None, "error": error},
        {"jsonrpc": "2.0", "id": 2, "result": {}},
    ]


def test_unreadable_content_length_header_is_skipped(monkeypatch):
    ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'

    code, out = _serve(monkeypatch, b"Content-Length: many\n" + ping)

    assert code == 0
    assert [json.loads(line)["id"] for line in out.splitlines()] == [2]


def test_answers_are_framed_with_their_byte_length_by_default(monkeypatch):
    request = '{"jsonrpc":"2.0","id":"ñ","method":"ping"}\n'.encode()

    _, out = _serve(monkeypatch, request, line_delimited=False)

    header, body = out.split(b"\r\n\r\n", 1)
    assert header == f"Content-Length: {len(body)}".encode()
    assert json.loads(body) == {"jsonrpc": "2.0", "id": "ñ", "result": {}}


@pytest.mark.parametrize(("opt_out", "reexecs"), [("", True), ("1", False)],
                         ids=["venv-present", "reexec-disabled"])
@pytest.mark.slow
def test_server_moves_itself_into_the_isolated_venv(tmp_path, opt_out, reexecs):
    venv_python = tmp_path / ".olimpus" / "interagents" / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text('#!/bin/sh\necho "venv:$1"\n')
    venv_python.chmod(0o700)
    env = {**os.environ, "HOME": str(tmp_path), "INTERAGENTS_NO_REEXEC": opt_out}

    proc = subprocess.run(
        [sys.executable, str(mcp_stdio._BIN_DIR / "mcp_stdio.py")],
        env=env, input="", capture_output=True, text=True, timeout=10,
    )

    expected = f"venv:{mcp_stdio._BIN_DIR / 'mcp_stdio.py'}\n" if reexecs else ""
    assert (proc.returncode, proc.stdout) == (0, expected)


def test_framed_requests_are_read_by_length_and_notifications_get_nothing(monkeypatch):
    def framed(body: bytes) -> bytes:
        return b"Content-Length: %d\r\nContent-Type: x\r\n\r\n%s" % (len(body), body)

    note = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    ping = b'{"jsonrpc":"2.0",\n"id":2,"method":"ping"}'

    code, out = _serve(monkeypatch, framed(note) + framed(ping))

    assert code == 0
    assert [json.loads(line) for line in out.splitlines()] == [
        {"jsonrpc": "2.0", "id": 2, "result": {}},
    ]
