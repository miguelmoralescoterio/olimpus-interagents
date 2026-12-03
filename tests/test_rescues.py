"""The rescue registry: what leaves a row, what the report may claim, and the
restore window the watchdog declares. Everything lives in temporary directories."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import runpy
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import websockets

from bin import (
    bootstrap, interagents, rescue_file, rescuelog, rescues, shared, vigil, watchdog,
)
from bin.ports import (
    LostEvents, RescueEntry, RescueLogMissing, RescueLogUnreadable, RescueRecords,
)
from bin.server import Server

ROOT = Path(__file__).resolve().parent.parent
LONG_AGO = "2000-01-01T00:00:00+00:00"
SINCE = "2026-12-01T00:00:00+00:00"
NOW = 1_000_000.0


def _at(hour: int) -> str:
    return f"2026-12-02T{hour:02d}:00:00+00:00"


def _entries(*rows):
    return tuple(
        RescueEntry(at=_at(hour), kind=kind, code=code) for hour, kind, code in rows
    )


def _registry():
    return bootstrap.open_rescue_log()


def _kinds():
    """(kind, code) per row; no rows when there is no registry at all."""
    try:
        entries = _registry().read().entries
    except RescueLogMissing:
        return []
    return [(e.kind, e.code) for e in entries]


def _write(*entries):
    path = _registry().path
    shared.secure_dir(path.parent)
    path.write_text("".join(
        json.dumps({"at": e.at, "kind": e.kind, "code": e.code, "agent": e.agent,
                    "count": e.count}) + "\n"
        for e in entries
    ))


def _watchdog_ran(seconds_ago: float = 0):
    shared.secure_dir(shared.data_dir())
    shared.watchdog_state_path().write_text(
        json.dumps({"checked_at": time.time() - seconds_ago}))


class TestFileRegistry:
    def test_a_new_registry_says_since_when_it_covers(self, tmp_data_dir):
        _registry().append(RescueEntry(at=_at(5), kind="server_down"))

        assert _registry().read() == RescueRecords(
            entries=(
                RescueEntry(at=_at(5), kind="opened"),
                RescueEntry(at=_at(5), kind="server_down"),
            ),
        )
        assert _registry().path.stat().st_mode & 0o777 == 0o600

    def test_it_opens_only_once(self, tmp_data_dir):
        for hour in (1, 2):
            _registry().append(RescueEntry(at=_at(hour), kind="server_down"))

        assert [kind for kind, _ in _kinds()] == ["opened", "server_down", "server_down"]

    def test_a_missing_registry_is_not_an_empty_one(self, tmp_data_dir):
        with pytest.raises(RescueLogMissing):
            _registry().read()

    def test_a_registry_that_cannot_be_read_is_unreadable(self, tmp_data_dir):
        _registry().path.mkdir(parents=True)

        with pytest.raises(RescueLogUnreadable) as error:
            _registry().read()

        assert not isinstance(error.value, RescueLogMissing)

    def test_damaged_lines_are_counted_and_do_not_swallow_the_next(self, tmp_data_dir):
        _write(RescueEntry(at=_at(1), kind="opened"))
        with open(_registry().path, "a") as stream:
            stream.write('{"no": "fields"}\n{"at": "cut sho')

        _registry().append(RescueEntry(at=_at(2), kind="server_down"))
        records = _registry().read()

        assert records.damaged == 2
        assert [e.kind for e in records.entries] == ["opened", "server_down"]


class TestRecorder:
    @pytest.mark.parametrize("rows, code", [
        ((), "first"),
        ([("server_started", "first")], "unclean"),
        ([("server_started", "first"), ("server_stopped", "")], "clean"),
        ([("server_started", "first"), ("server_down", "")], "unclean"),
        ([("server_down", "")], "first"),
    ])
    def test_a_start_says_how_the_previous_run_ended(self, tmp_data_dir, rows, code):
        if rows:
            _write(*_entries(*[(i, kind, c) for i, (kind, c) in enumerate(rows)]))

        bootstrap.open_rescue_recorder().server_started()

        assert _kinds()[-1] == ("server_started", code)

    def test_an_unreadable_registry_makes_the_previous_run_unknown(self):
        written: list[RescueEntry] = []

        class Unreadable:
            def read(self):
                raise RescueLogUnreadable("OSError")

            def append(self, entry):
                written.append(entry)

        rescuelog.RescueRecorder(Unreadable(), failures=None).server_started()

        assert [(e.kind, e.code) for e in written] == [("server_started", "unknown")]

    def test_a_lost_entry_is_counted_and_never_raises(self, tmp_data_dir):
        _registry().path.mkdir(parents=True)

        recorded = bootstrap.open_rescue_recorder().note("server_down")

        lost = bootstrap.open_rescue_failure_trace().read()
        assert recorded is False
        assert lost is not None and lost.count == 1


class TestSummary:
    def test_each_kind_of_incident_is_counted_apart(self):
        records = RescueRecords(_entries(
            (1, "server_started", "first"), (2, "server_down", ""),
            (3, "manual", "other"), (4, "server_started", "unclean"),
            (5, "server_started", "unknown"), (6, "server_started", "clean"),
            (7, "server_up", ""),
        ))

        summary = rescuelog.summarize(records, SINCE)

        assert (summary.manual, summary.outages, summary.crashes, summary.restarts) == (
            1, 1, 2, 1)

    def test_entries_before_the_window_are_left_out(self):
        records = RescueRecords(_entries((1, "manual", "other"), (9, "manual", "other")))

        assert rescuelog.summarize(records, _at(5)).manual == 1

    @pytest.mark.parametrize("later, expected", [
        ([(2, "server_up", "")], f"back at {_at(2)}, no manual action noted before it"),
        ([(2, "server_started", "unclean")],
         f"back at {_at(2)}, no manual action noted before it"),
        ([(2, "manual", "other"), (3, "server_up", "")],
         f"back at {_at(3)}, after a manual action"),
        ([(2, "watch_gap", "")], "not seen back"),
    ])
    def test_an_outage_says_whether_it_came_back(self, later, expected):
        entries = _entries((1, "server_down", ""), *later)

        assert rescuelog.outcome(entries, 0) == expected


def _spots(entries=None, *, damaged=0, lost=None, last_pass_at=NOW):
    records = RescueRecords(
        (RescueEntry(at=LONG_AGO, kind="opened"),) if entries is None else entries, damaged)
    return rescuelog.blind_spots(
        records, SINCE, lost=lost, last_pass_at=last_pass_at, now=NOW, stale_after_s=360)


class TestBlindSpots:
    def test_a_covered_window_has_none(self):
        assert _spots() == []

    @pytest.mark.parametrize("kwargs, reason", [
        ({"entries": ()}, "the registry only covers since an unknown moment"),
        ({"entries": (RescueEntry(at=_at(1), kind="opened"),)},
         f"the registry only covers since {_at(1)}"),
        ({"damaged": 2}, "2 damaged lines in the registry"),
        ({"lost": LostEvents(count=1, last_at=_at(1), last_error="OSError")},
         "entries could not be written"),
        ({"lost": LostEvents(count=None, last_at="", last_error="OSError")},
         "entries could not be written"),
        ({"last_pass_at": None}, "no watchdog pass is on record"),
        ({"last_pass_at": NOW - 361}, "the watchdog has not run for 361 s"),
    ])
    def test_whatever_is_unknown_is_said(self, kwargs, reason):
        assert _spots(**kwargs) == [reason]

    def test_a_loss_older_than_the_window_is_outside_it(self):
        lost = LostEvents(count=1, last_at=LONG_AGO, last_error="OSError")

        assert _spots(lost=lost) == []


def _covered(*rows):
    now = datetime.now(tz=timezone.utc)
    _write(RescueEntry(at=LONG_AGO, kind="opened"), *[
        RescueEntry(at=(now - timedelta(hours=1)).isoformat(), kind=kind, code=code, **extra)
        for kind, code, extra in rows
    ])
    _watchdog_ran()


class TestReportCommand:
    def test_zero_rescues_read_whole_exits_zero(self, tmp_data_dir, capsys):
        _covered()

        assert rescues.main(["report"]) == 0

        out = capsys.readouterr()
        assert out.out.splitlines()[0] == (
            "last 7 days: manual rescues noted=0 outages=0 crashes=0 restarts=0")
        assert out.out.splitlines()[1:] == [
            "These count only what left a trace: a manual action nobody noted does not appear.",
            "A hung agent leaves no row here: a quiet report does not mean every agent is alive.",
        ]
        assert out.err == ""

    def test_no_registry_is_not_zero_rescues(self, tmp_data_dir, capsys):
        assert rescues.main(["report"]) == rescues.EXIT_UNREADABLE

        out = capsys.readouterr()
        assert out.out == ""
        assert "This does not mean there were no rescues." in out.err

    def test_a_partial_answer_exits_three(self, tmp_data_dir, capsys):
        _covered()
        _watchdog_ran(seconds_ago=3600)

        assert rescues.main(["report"]) == rescues.EXIT_INCOMPLETE

        out = capsys.readouterr()
        assert out.out.splitlines()[1:3] == list(rescues.LIMITS)
        assert "INCOMPLETE: the watchdog has not run for" in out.err

    @pytest.mark.parametrize("content", [None, "not json", "{}", "[]"])
    def test_an_unusable_watchdog_state_is_incomplete(self, tmp_data_dir, capsys, content):
        _covered()
        shared.watchdog_state_path().unlink()
        if content is not None:
            shared.watchdog_state_path().write_text(content)

        assert rescues.main(["report"]) == rescues.EXIT_INCOMPLETE
        assert "no watchdog pass is on record" in capsys.readouterr().err

    def test_each_row_is_listed_with_what_it_was(self, tmp_data_dir, capsys):
        _covered(
            ("server_down", "", {}),
            ("manual", "disconnected-agent", {"agent": "luffy"}),
            ("watch_gap", "", {"count": 900}),
        )

        rescues.main(["report", "--days", "1"])

        lines = [line.split(" ", 1)[1].strip() for line in
                 capsys.readouterr().out.splitlines()[1 + len(rescues.LIMITS):]]
        assert lines == [
            "server_down -> not seen back",
            "manual disconnected-agent luffy",
            "watch_gap 900s",
        ]

    @pytest.mark.parametrize("days", ["0", "3651", "x"])
    def test_a_window_that_makes_no_sense_is_refused(self, days):
        with pytest.raises(SystemExit):
            rescues.main(["report", "--days", days])


class TestNoteCommand:
    def test_a_manual_action_leaves_a_row(self, tmp_data_dir, capsys):
        assert rescues.main(["note", "--what", "killed-process", "--agent", "luffy"]) == 0

        entry = _registry().read().entries[-1]
        assert (entry.kind, entry.code, entry.agent) == ("manual", "killed-process", "luffy")
        assert capsys.readouterr().out == "noted: manual killed-process\n"

    def test_a_note_that_was_not_written_is_an_error(self, tmp_data_dir, capsys):
        _registry().path.mkdir(parents=True)

        assert rescues.main(["note", "--what", "other"]) == 1
        assert "NOT recorded" in capsys.readouterr().err

    @pytest.mark.parametrize("argv", [
        ["note"], ["note", "--what", "coffee"],
        ["note", "--what", "other", "--agent", "Not A Name"],
    ])
    def test_free_text_is_not_accepted(self, tmp_data_dir, argv):
        with pytest.raises(SystemExit):
            rescues.main(argv)

        assert not _registry().path.exists()

    def test_the_wrapper_forwards_to_it(self, monkeypatch):
        calls = []
        monkeypatch.setattr(interagents, "_exec_script", lambda *a: calls.append(a) or 0)
        monkeypatch.setattr(sys, "argv", ["interagents", "rescues", "report", "--days", "2"])

        assert interagents.main() == 0
        assert calls == [("rescues.py", ["report", "--days", "2"])]

    def test_the_script_runs_on_its_own(self, tmp_data_dir, monkeypatch):
        monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
        monkeypatch.setattr(sys, "argv", [rescues.__file__, "report"])

        with pytest.raises(SystemExit) as stopped:
            runpy.run_path(rescues.__file__, run_name="__main__")

        assert stopped.value.code == rescues.EXIT_UNREADABLE


class TestScriptBootstrap:
    def test_it_re_executes_under_the_runtime_venv(self, tmp_path, monkeypatch):
        python = tmp_path / ".olimpus" / "interagents" / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.touch()
        calls = []

        def execv(path, argv):
            calls.append((path, argv))
            raise SystemExit(0)

        monkeypatch.delenv("INTERAGENTS_NO_REEXEC", raising=False)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        monkeypatch.setattr(os, "execv", execv)
        monkeypatch.setattr(sys, "argv", [rescues.__file__, "report"])

        with pytest.raises(SystemExit):
            runpy.run_path(rescues.__file__)

        assert calls == [(str(python), [str(python), rescues.__file__, "report"])]

    def test_it_finds_its_package_when_run_from_anywhere(self, monkeypatch):
        skill = str(Path(rescues.__file__).resolve().parent.parent)
        monkeypatch.setenv("INTERAGENTS_NO_REEXEC", "1")
        monkeypatch.setattr(sys, "path", [p for p in sys.path if p != skill])

        runpy.run_path(rescues.__file__)

        assert sys.path[0] == skill


class TestServerLeavesRows:
    async def test_dropping_an_agent_by_hand_leaves_a_manual_row(
        self, tmp_data_dir, free_port,
    ):
        shared.secure_dir(tmp_data_dir)
        token = shared.ensure_token(shared.token_path())
        server = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
        task = asyncio.create_task(server.serve())
        await server.wait_ready()
        sockets = []
        for name in ("milk", "luffy"):
            ws = await websockets.connect(f"ws://127.0.0.1:{free_port}/")
            await ws.send(json.dumps({
                "op": "hello", "role": "agent", "name": name, "label": "test",
                "session_id": f"{name}-session", "token": token, "pid": os.getpid(),
                "cwd": "/",
            }))
            assert json.loads(await ws.recv())["op"] == "welcome"
            sockets.append(ws)

        await sockets[0].send(json.dumps({"op": "disconnect_peer", "name": "luffy"}))
        while json.loads(await sockets[0].recv())["op"] != "disconnected_ok":
            pass
        server.stop()
        await asyncio.wait_for(task, timeout=5.0)

        manual = [e for e in _registry().read().entries if e.kind == "manual"]
        assert [(e.code, e.agent) for e in manual] == [("disconnected-agent", "luffy")]

    async def test_a_clean_run_leaves_a_start_and_a_stop(self, tmp_data_dir, free_port):
        shared.secure_dir(tmp_data_dir)
        for _ in range(2):
            server = Server(host="127.0.0.1", port=free_port, idle_shutdown_minutes=10)
            task = asyncio.create_task(server.serve())
            await server.wait_ready()
            server.stop()
            await asyncio.wait_for(task, timeout=5.0)

        assert _kinds() == [
            ("opened", ""), ("server_started", "first"), ("server_stopped", ""),
            ("server_started", "clean"), ("server_stopped", ""),
        ]


def _pass(port, *argv):
    return watchdog.main(["--port", str(port), *argv])


def _watchdog_log():
    return [json.loads(line) for line in watchdog.log_path().read_text().splitlines()]


class TestWatchdogLeavesRows:
    def test_a_server_that_is_down_leaves_a_row(self, tmp_data_dir, free_port):
        _pass(free_port)

        assert _kinds() == [("opened", ""), ("server_down", "")]

    def test_a_gap_between_passes_is_recorded_with_its_length(
        self, tmp_data_dir, free_port, monkeypatch,
    ):
        monkeypatch.setattr(watchdog, "probe", lambda *a: vigil.Probe(up=True, pid=1))
        _watchdog_ran(seconds_ago=8 * 3600)

        _pass(free_port)

        assert [kind for kind, _ in _kinds()] == ["opened", "watch_gap"]
        gap = _registry().read().entries[-1]
        assert 8 * 3600 <= gap.count < 8 * 3600 + 60

    def test_passes_on_schedule_leave_nothing(self, tmp_data_dir, free_port, monkeypatch):
        monkeypatch.setattr(watchdog, "probe", lambda *a: vigil.Probe(up=True, pid=1))
        _watchdog_ran(seconds_ago=watchdog.PASS_INTERVAL_S)

        _pass(free_port)

        assert not _registry().path.exists()


def _window_minutes() -> int:
    seconds = vigil.restore_window_s(watchdog.VERIFY_EVERY_S, watchdog.PASS_INTERVAL_S)
    return int(seconds // 60)


class TestDeclaredRestoreWindow:
    @pytest.mark.parametrize("verify_every, interval, window", [
        (1800, 120, 1920), (600, 120, 720), (0, 60, 60),
    ])
    def test_it_is_the_verification_period_plus_one_pass(self, verify_every, interval, window):
        assert vigil.restore_window_s(verify_every, interval) == window

    def test_the_pass_interval_is_the_one_launchd_uses(self):
        plist = ROOT / "docs" / "supervisors" / "local.olimpus.interagents.watchdog.plist"
        job = plistlib.loads(plist.read_bytes())

        assert job["StartInterval"] == watchdog.PASS_INTERVAL_S
        assert float(job["ProgramArguments"][job["ProgramArguments"].index(
            "--verify-every-seconds") + 1]) == watchdog.VERIFY_EVERY_S

    @pytest.mark.parametrize("path", [
        "skills/interagents/SKILL.md",
        "plugins/interagents-codex/skills/interagents/SKILL.md",
        "docs/supervisors/README.md",
    ])
    def test_the_documents_declare_the_window_the_code_computes(self, path):
        text = " ".join((ROOT / path).read_text().split())

        assert f"up to {_window_minutes()} minutes of writes" in text

    @pytest.mark.parametrize("argv, window", [
        ([], 1920.0), (["--verify-every-seconds", "600"], 720.0),
    ])
    def test_the_watchdog_states_it_for_the_period_it_runs_with(
        self, tmp_data_dir, free_port, argv, window,
    ):
        shared.secure_dir(shared.data_dir())
        bootstrap.open_store().close()

        _pass(free_port, *argv)

        state = json.loads(shared.watchdog_state_path().read_text())
        verified = [e for e in _watchdog_log() if e["event"] == "backup_verified"]
        assert state["restore_window_s"] == window
        assert [e.get("restore_window_s") for e in verified] == [window]
