"""The `interagents` CLI that Codex, Kiro and plain terminals go through.

Each case pins the helper script and the exact argv the subcommand hands to it.
"""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bin import interagents, shared

EXEC_RETURNED = 127
USAGE_ERROR = 2
CHILD_FAILURE = 3
PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600


@pytest.fixture
def executed(monkeypatch, tmp_path):
    """Record what would replace this process instead of replacing it."""
    calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(interagents, "VENV_PY", tmp_path / "no-venv" / "python")
    monkeypatch.setattr(interagents.os, "execv", lambda path, argv: calls.append((path, argv)))
    return calls


def _run(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["interagents", *argv])
    return interagents.main()


def _expected(script: str, *args: str) -> list[tuple[str, list[str]]]:
    target = interagents.BIN_DIR / script
    assert target.is_file(), f"{script} does not exist"
    return [(sys.executable, [sys.executable, str(target), *args])]


DISPATCH = {
    "connect-bare": (["connect"], "client.py", []),
    "connect-all-flags": (
        ["connect", "--name", "codex-api", "--label", "codex", "--host", "h",
         "--port", "7001", "--verbose"],
        "client.py",
        ["--name", "codex-api", "--label", "codex", "--host", "h", "--port", "7001",
         "--verbose"],
    ),
    "name-shorthand": (["codex-main"], "client.py", ["--name", "codex-main"]),
    "disconnect-own": (["disconnect"], "disconnect.py", []),
    "disconnect-other": (["disconnect", "--name", "beta"], "disconnect.py", ["--name=beta"]),
    "disconnect-empty-name": (["disconnect", "--name", ""], "disconnect.py", ["--name="]),
    "list": (["list"], "list.py", []),
    "status": (["status"], "list.py", ["--self"]),
    "drain": (["drain"], "drain.py", ["--limit", "50"]),
    "drain-peek": (["drain", "--limit", "7", "--peek"], "drain.py",
                   ["--limit", "7", "--peek"]),
    "loop": (["loop"], "loop.py", ["--interval-seconds", "120", "--limit", "50"]),
    "loop-once": (
        ["loop", "--interval-seconds", "5", "--limit", "3", "--once"],
        "loop.py", ["--interval-seconds", "5.0", "--limit", "3", "--once"],
    ),
    "send": (["send", "beta", "run", "the", "tests"], "send.py",
             ["--to", "beta", "--text", "run the tests"]),
    "send-reply": (
        ["send", "--in-reply-to-message-id", "m1", "beta", "answer:", "ok"],
        "send.py",
        ["--to", "beta", "--text", "answer: ok", "--in-reply-to-message-id", "m1"],
    ),
    "broadcast": (["broadcast", "hola", "equipo"], "send.py",
                  ["--all", "--text", "hola equipo"]),
    "broadcast-reply": (
        ["broadcast", "--in-reply-to-message-id", "m1", "done:", "ok"],
        "send.py",
        ["--all", "--text", "done: ok", "--in-reply-to-message-id", "m1"],
    ),
    "mcp-stdio": (["mcp-stdio"], "mcp_stdio.py", []),
    "get-message": (["get-message", "m1"], "state.py", ["get-message", "m1"]),
    "export": (["export"], "state.py", ["export", "--table", "all", "--limit", "1000"]),
    "export-text-limit-floor": (
        ["export", "--table", "messages", "--limit", "0", "--include-text"],
        "state.py",
        ["export", "--table", "messages", "--limit", "1", "--include-text"],
    ),
    "mark-read": (["mark-read", "m1"], "state.py", ["mark-read", "m1"]),
    "mark-replied": (["mark-replied", "m1"], "state.py", ["mark-replied", "m1"]),
    "mark-replied-with-reply": (
        ["mark-replied", "m1", "--reply-message-id", "m2"],
        "state.py", ["mark-replied", "m1", "--reply-message-id", "m2"],
    ),
    "mark-skipped": (["mark-skipped", "m1"], "state.py", ["mark-skipped", "m1"]),
    "mark-skipped-reason": (
        ["mark-skipped", "m1", "--reason", "dup"],
        "state.py", ["mark-skipped", "m1", "--reason", "dup"],
    ),
    "mark-failed": (["mark-failed", "m1"], "state.py", ["mark-failed", "m1"]),
    "mark-failed-reason": (
        ["mark-failed", "m1", "--reason", "boom"],
        "state.py", ["mark-failed", "m1", "--reason", "boom"],
    ),
    # These own their options, so they must reach the script untouched.
    "maintenance": (["maintenance", "vacuum", "--yes"], "maintenance.py", ["vacuum", "--yes"]),
    "rescues": (["rescues", "--help"], "rescues.py", ["--help"]),
    "decisions": (["decisions", "list"], "decisions.py", ["list"]),
    "project-memory": (["project-memory", "show"], "project_memory.py", ["show"]),
    "hook": (["hook", "--event", "stop"], "hook.py", ["--event", "stop"]),
}


@pytest.mark.parametrize(("argv", "script", "args"), DISPATCH.values(), ids=DISPATCH.keys())
def test_subcommand_runs_its_helper_with_these_arguments(
    monkeypatch, executed, argv, script, args,
):
    try:
        code = _run(monkeypatch, *argv)
    except SystemExit as stopped:
        pytest.fail(f"interagents {' '.join(argv)} was rejected with exit {stopped.code}")

    assert executed == _expected(script, *args), f"interagents {' '.join(argv)}"
    assert code == EXEC_RETURNED


def test_helpers_run_under_the_isolated_venv_when_it_exists(monkeypatch, executed, tmp_path):
    venv_python = tmp_path / "python"
    venv_python.write_text("")
    monkeypatch.setattr(interagents, "VENV_PY", venv_python)

    _run(monkeypatch, "list")

    assert executed == [(
        str(venv_python), [str(venv_python), str(interagents.BIN_DIR / "list.py")],
    )]


@pytest.mark.parametrize("command", [["send", "beta"], ["broadcast"]], ids=["send", "broadcast"])
@pytest.mark.parametrize("words", [[], ["   "]], ids=["no-words", "blank"])
def test_message_without_text_is_refused_before_reaching_the_bus(
    monkeypatch, executed, capsys, command, words,
):
    with pytest.raises(SystemExit) as stopped:
        _run(monkeypatch, *command, *words)

    assert stopped.value.code == USAGE_ERROR
    assert f"{command[0]} requires message text" in capsys.readouterr().err
    assert executed == []


@pytest.mark.parametrize(
    "argv",
    [[], ["connect"], ["drain", "--limit", "5"], ["Not_A_Name"], ["--help"]],
    ids=["empty", "connect", "known-command", "invalid-name", "option"],
)
def test_shorthand_only_rewrites_a_valid_unknown_name(argv):
    assert interagents._normalize_argv(list(argv)) == argv


def test_connect_daemon_hands_the_client_flags_to_the_background_start(monkeypatch, executed):
    started: list[list[str]] = []
    monkeypatch.setattr(interagents, "_start_daemon", lambda args: started.append(args) or 5)

    code = _run(monkeypatch, "connect", "--daemon", "--name", "codex-api", "--port", "7001")

    assert started == [["--name", "codex-api", "--port", "7001"]]
    assert code == 5
    assert executed == []


def test_install_deps_subcommand_reaches_the_installer(monkeypatch, executed):
    installs: list[bool] = []
    monkeypatch.setattr(interagents, "_install_deps", lambda: installs.append(True) or 0)

    assert _run(monkeypatch, "install-deps") == 0
    assert installs == [True]
    assert executed == []


# --- install-deps ---------------------------------------------------------


@pytest.fixture
def installer(monkeypatch, tmp_path):
    venv = tmp_path / "home" / "venv"
    commands: list[list[str]] = []
    monkeypatch.setattr(interagents, "VENV", venv)
    monkeypatch.setattr(interagents.subprocess, "check_call", commands.append)
    return SimpleNamespace(venv=venv, commands=commands)


def test_install_deps_with_uv_builds_the_isolated_venv(monkeypatch, installer, capsys):
    monkeypatch.setattr(interagents.shutil, "which", {"uv": "/bin/uv"}.get)

    assert interagents._install_deps() == 0

    venv = str(installer.venv)
    assert installer.commands == [
        ["/bin/uv", "venv", venv],
        ["/bin/uv", "pip", "install", "-p", venv, "-r", str(interagents.REQS)],
    ]
    assert stat.S_IMODE(installer.venv.parent.stat().st_mode) == PRIVATE_DIR
    assert f"installed runtime deps in {venv}" in capsys.readouterr().out


def test_install_deps_without_uv_uses_the_venv_module(monkeypatch, installer):
    monkeypatch.setattr(interagents.shutil, "which", {}.get)

    assert interagents._install_deps() == 0

    assert installer.commands == [
        [sys.executable, "-m", "venv", str(installer.venv)],
        [str(installer.venv / "bin" / "pip"), "install", "-r", str(interagents.REQS)],
    ]


@pytest.mark.parametrize(
    ("found", "failing_step"),
    [({}, "venv"), ({}, "install"), ({"uv": "/bin/uv"}, "venv"), ({"uv": "/bin/uv"}, "install")],
    ids=["pip-venv", "pip-install", "uv-venv", "uv-install"],
)
def test_install_deps_failure_is_not_reported_as_installed(
    monkeypatch, installer, capsys, found, failing_step,
):
    def fail(command):
        if failing_step in command:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(interagents.shutil, "which", found.get)
    monkeypatch.setattr(interagents.subprocess, "check_call", fail)

    with pytest.raises(subprocess.CalledProcessError):
        interagents._install_deps()

    assert "installed" not in capsys.readouterr().out


# --- connect --daemon -----------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def daemon(monkeypatch, tmp_data_dir, tmp_path):
    """A fake client.py: `writes_state_at` and `exit_code` drive its life."""
    fake = SimpleNamespace(
        clock=_Clock(), writes_state_at=None, exit_code=None, spawned=[], pid=4321,
    )
    state_path = shared.client_session_path("listener-1")

    def poll():
        return fake.exit_code

    def popen(command, **kwargs):
        fake.spawned.append((command, kwargs))
        return SimpleNamespace(pid=fake.pid, poll=poll)

    def sleep(seconds):
        fake.clock.sleep(seconds)
        if fake.writes_state_at is not None and fake.clock.now >= fake.writes_state_at:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{}")

    monkeypatch.setattr(interagents, "VENV_PY", tmp_path / "no-venv" / "python")
    monkeypatch.setattr(interagents.shared, "resolve_listener_key", lambda: "listener-1")
    monkeypatch.setattr(interagents.subprocess, "Popen", popen)
    monkeypatch.setattr(
        interagents, "time", SimpleNamespace(time=fake.clock.time, sleep=sleep),
    )
    return fake


def test_daemon_start_succeeds_once_the_listener_writes_its_state(daemon, capsys):
    daemon.writes_state_at = 0.3

    assert interagents._start_daemon(["--name", "codex-api"]) == 0

    [(command, options)] = daemon.spawned
    assert command == [
        sys.executable, str(interagents.BIN_DIR / "client.py"), "--name", "codex-api",
    ]
    assert options["start_new_session"] is True, "must outlive the calling terminal"
    assert options["stdin"] is subprocess.DEVNULL
    assert options["stdout"] is options["stderr"]
    assert isinstance(options["stdout"], io.TextIOWrapper) and options["stdout"].closed
    log_path = shared.data_dir() / "client.log"
    assert stat.S_IMODE(os.stat(log_path).st_mode) == PRIVATE_FILE
    assert f"started interagents daemon pid={daemon.pid}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("exit_code", "returned"), [(CHILD_FAILURE, CHILD_FAILURE), (0, 1)],
    ids=["failed", "exited-clean-without-state"],
)
def test_daemon_that_dies_before_connecting_is_a_failure(daemon, capsys, exit_code, returned):
    daemon.exit_code = exit_code

    assert interagents._start_daemon([]) == returned

    assert f"exited with code {exit_code}" in capsys.readouterr().err
    assert daemon.clock.now == 0.0, "a dead child must not be waited for"


def test_daemon_that_never_writes_state_gives_up_after_five_seconds(daemon, capsys):
    assert interagents._start_daemon([]) == 1

    assert 5.0 <= daemon.clock.now < 5.2
    assert "did not write session state" in capsys.readouterr().err


def test_daemon_log_is_closed_when_the_process_cannot_start(daemon, monkeypatch):
    handles = []

    def refuse(command, **kwargs):
        handles.append(kwargs["stdout"])
        raise OSError("no fork")

    monkeypatch.setattr(interagents.subprocess, "Popen", refuse)

    with pytest.raises(OSError, match="no fork"):
        interagents._start_daemon([])

    assert handles[0].closed


@pytest.mark.slow
def test_script_runs_as_an_entry_point_from_any_directory(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    proc = subprocess.run(
        [sys.executable, str(interagents.BIN_DIR / "interagents.py"), "send", "beta"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
    )

    assert proc.returncode == USAGE_ERROR, proc.stderr
    assert "send requires message text" in proc.stderr
