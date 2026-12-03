"""The decision inbox: who may answer, that an answer is given once, how long a
question waited, and what `list` may claim. Everything lives in temporary
directories."""

from __future__ import annotations

import json
import runpy
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import pytest

from bin import bootstrap, decisionbox, decisions, interagents, shared, storage
from bin.ports import Decision

ASKED = datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)
LATER = ASKED + timedelta(hours=26, minutes=5)
QUESTION = "may I drop the table canary-4417"
ANSWER = "only the clone canary-9920"
WHOLE, UNREADABLE, PARTIAL = 0, 1, 3


class FixedClock:
    def __init__(self, at=ASKED):
        self.at = at

    def now(self):
        return self.at


@pytest.fixture(autouse=True)
def plain_terminal(monkeypatch):
    """The suite may itself run inside an agent; these tests do not."""
    monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: -1)


@pytest.fixture
def clock(monkeypatch):
    fixed = FixedClock()
    monkeypatch.setattr(bootstrap, "SystemClock", lambda: fixed)
    return fixed


@pytest.fixture
def db(tmp_data_dir):
    storage.connect().close()
    return storage.db_path()


def _connected_as(name):
    path = shared.client_session_path(shared.resolve_listener_key())
    shared.secure_dir(path.parent)
    path.write_text(json.dumps({"name": name}))


def _stored():
    store = bootstrap.open_decisions()
    try:
        return store.decisions(include_closed=True)
    finally:
        store.close()


def _ask(capsys, by="luffy", text=QUESTION):
    code = decisions.main(["ask", "--by", by, "--text", text])
    out = capsys.readouterr().out
    assert code == WHOLE, "the question is stored"
    return out.split("id=")[1].split()[0]


def _events():
    conn = sqlite3.connect(storage.db_path())
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("select * from events order by rowid")]
    finally:
        conn.close()


# --- who may answer ---------------------------------------------------------

@pytest.mark.parametrize("answerer", ["luffy", "luffy-2"])
def test_an_agent_cannot_answer_its_own_question(db, clock, capsys, answerer):
    decision = _ask(capsys)

    code = decisions.main(["answer", decision, "--by", answerer, "--text", ANSWER])

    assert code == UNREADABLE, "refused"
    assert "its own question" in capsys.readouterr().err
    assert _stored()[0].answered_by == "", "nothing was written"


def test_a_session_cannot_answer_itself_by_signing_as_another(db, clock, capsys):
    decision = _ask(capsys)
    _connected_as("luffy")

    code = decisions.main(["answer", decision, "--by", "miguel", "--text", ANSWER])

    assert code == UNREADABLE, "refused"
    assert "this session is luffy" in capsys.readouterr().err
    assert _stored()[0].answered_by == "", "nothing was written"


def test_a_connected_session_answers_under_its_own_name(db, clock, capsys):
    decision = _ask(capsys)
    _connected_as("milk")
    clock.at = LATER

    code = decisions.main(["answer", decision, "--text", ANSWER])

    row = _stored()[0]
    assert code == WHOLE
    assert (row.answered_by, row.answer, row.answered_at) == (
        "milk", ANSWER, LATER.isoformat())
    assert f"answered: id={decision} waited=1d02h" in capsys.readouterr().out


def test_a_session_cannot_ask_as_somebody_else(db, clock, capsys):
    _connected_as("luffy")

    code = decisions.main(["ask", "--by", "milk", "--text", QUESTION])

    assert code == UNREADABLE
    assert _stored() == [], "nothing was filed in another name"


@pytest.mark.parametrize("argv", [
    ["ask", "--text", QUESTION], ["answer", "abc", "--text", ANSWER], ["withdraw", "abc"],
])
def test_a_plain_terminal_has_to_say_who_it_is(db, clock, capsys, argv):
    assert decisions.main(argv) == UNREADABLE
    assert "say who you are" in capsys.readouterr().err


def test_a_name_that_is_not_an_agent_name_is_rejected(db, capsys):
    with pytest.raises(SystemExit):
        decisions.main(["ask", "--by", "Not A Name", "--text", QUESTION])
    assert "--by is not an agent name" in capsys.readouterr().err


# --- an answer is given once ------------------------------------------------

def test_a_second_answer_does_not_replace_the_first(db, clock, capsys):
    decision = _ask(capsys)
    clock.at = ASKED + timedelta(minutes=3)
    decisions.main(["answer", decision, "--by", "milk", "--text", ANSWER])
    first = _stored()[0]
    clock.at = LATER

    code = decisions.main(["answer", decision, "--by", "nami", "--text", "yes, all"])

    assert code == UNREADABLE
    assert "already answered by milk" in capsys.readouterr().err
    assert _stored()[0] == first, "answer, author and time are untouched"


def test_the_store_itself_refuses_to_overwrite(db):
    store = bootstrap.open_decisions()
    store.add_decision(Decision("aa", "luffy", QUESTION, ASKED.isoformat()))
    store.answer_decision("aa", by="milk", answer=ANSWER, at=ASKED.isoformat())

    answered = store.answer_decision("aa", by="nami", answer="no", at=LATER.isoformat())
    withdrawn = store.withdraw_decision("aa", by="luffy", at=LATER.isoformat())

    row = store.get_decision("aa")
    store.close()
    assert (answered, withdrawn) == (False, False), "a closed one is not written again"
    assert (row.answered_by, row.answered_at, row.withdrawn_at) == (
        "milk", ASKED.isoformat(), "")


class ClosedMeanwhile:
    def get_decision(self, decision_id):
        return Decision(decision_id, "luffy", QUESTION, ASKED.isoformat())

    def answer_decision(self, decision_id, **_):
        return False

    def withdraw_decision(self, decision_id, **_):
        return False


@pytest.mark.parametrize("act", [
    lambda s, c: decisionbox.answer(
        s, c, decision_id="aa", by="milk", answer_text=ANSWER),
    lambda s, c: decisionbox.withdraw(s, c, decision_id="aa", by="luffy"),
])
def test_losing_the_race_to_close_is_reported_as_a_failure(act):
    with pytest.raises(decisionbox.DecisionError, match="closed meanwhile"):
        act(ClosedMeanwhile(), FixedClock())


def test_an_unknown_id_is_refused(db, clock, capsys):
    assert decisions.main(["answer", "nope", "--by", "milk", "--text", "x"]) == UNREADABLE
    assert "no decision with that id" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["   ", "x" * (decisionbox.MAX_TEXT + 1)])
def test_an_empty_or_oversized_question_is_refused(db, clock, capsys, text):
    assert decisions.main(["ask", "--by", "luffy", "--text", text]) == UNREADABLE
    assert _stored() == []


# --- withdraw ---------------------------------------------------------------

def test_only_the_asker_withdraws(db, clock, capsys):
    decision = _ask(capsys)

    refused = decisions.main(["withdraw", decision, "--by", "milk"])
    still_open = _stored()[0].withdrawn_at
    done = decisions.main(["withdraw", decision, "--by", "luffy"])
    capsys.readouterr()
    late = decisions.main(["answer", decision, "--by", "milk", "--text", ANSWER])

    assert (refused, still_open) == (UNREADABLE, ""), "nobody else makes it vanish"
    assert (done, _stored()[0].withdrawn_by) == (WHOLE, "luffy")
    assert late == UNREADABLE
    assert "already withdrawn by luffy" in capsys.readouterr().err


# --- waiting time -----------------------------------------------------------

def test_waiting_time_runs_until_now_while_open_and_stops_when_closed(db, clock, capsys):
    first = _ask(capsys)
    second = _ask(capsys)
    clock.at = ASKED + timedelta(minutes=7)
    decisions.main(["answer", second, "--by", "milk", "--text", ANSWER])
    clock.at = LATER

    store = bootstrap.open_decisions()
    rows = decisionbox.listing(store, clock, include_closed=True)
    store.close()

    waited = {r.decision.id: (r.state, r.waited_s) for r in rows}
    assert waited == {
        first: ("open", (LATER - ASKED).total_seconds()),
        second: ("answered", 7 * 60),
    }


def test_list_shows_open_ones_by_default_and_the_longest_wait(db, clock, capsys):
    kept = _ask(capsys)
    gone = _ask(capsys)
    decisions.main(["withdraw", gone, "--by", "luffy"])
    capsys.readouterr()
    clock.at = ASKED + timedelta(hours=2, minutes=1)

    decisions.main(["list"])
    default = capsys.readouterr().out
    decisions.main(["list", "--all"])
    everything = capsys.readouterr().out

    assert default.startswith("open=1 longest_waiting=2h01m\n")
    assert kept in default and gone not in default
    assert gone in everything and "withdrawn" in everything


# --- the three states of list -----------------------------------------------

def test_list_exits_0_when_whole_even_with_nothing_pending(db, capsys):
    code = decisions.main(["list"])

    out = capsys.readouterr()
    assert code == WHOLE
    assert (out.out, out.err) == ("open=0 longest_waiting=-\n", "")


def test_list_exits_3_when_a_row_cannot_be_dated(db, clock, capsys):
    store = bootstrap.open_decisions()
    store.add_decision(Decision("broken", "luffy", QUESTION, "yesterday-ish"))
    store.close()

    code = decisions.main(["list"])

    out = capsys.readouterr()
    assert code == PARTIAL
    assert "broken" in out.out, "the damaged row is still shown"
    assert "PARTIAL: 1 rows have times" in out.err


def test_list_exits_3_after_a_question_could_not_be_stored(db, clock, capsys, monkeypatch):
    def refuse(self, decision):
        raise sqlite3.OperationalError("disk is full")

    with monkeypatch.context() as broken:
        broken.setattr(storage.SqliteDecisions, "add_decision", refuse)
        asked = decisions.main(["ask", "--by", "luffy", "--text", QUESTION])
    failure = capsys.readouterr().err

    code = decisions.main(["list"])

    assert asked == UNREADABLE
    assert "decisions unavailable: OperationalError" in failure
    assert code == PARTIAL, "an empty list is not 'nobody asked'"
    err = capsys.readouterr().err
    assert "1 questions could not be stored" in err
    assert str(bootstrap.open_decision_failure_trace().path) in err


def test_a_damaged_loss_counter_is_still_partial(db, capsys):
    bootstrap.open_decision_failure_trace().path.write_text("{not json")

    assert decisions.main(["list"]) == PARTIAL
    assert "an unknown number of questions" in capsys.readouterr().err


@pytest.mark.parametrize("breakage", ["missing", "persistence_off", "not_a_database"])
def test_list_exits_1_and_prints_no_list_when_it_cannot_read(
    tmp_data_dir, capsys, monkeypatch, breakage,
):
    if breakage == "persistence_off":
        storage.connect().close()
        monkeypatch.setenv(storage.SQLITE_ENABLED_ENV, "0")
    elif breakage == "not_a_database":
        shared.secure_dir(tmp_data_dir)
        storage.db_path().write_bytes(b"this is not sqlite, not even close" * 40)

    code = decisions.main(["list"])

    assert code == UNREADABLE
    assert capsys.readouterr().out == "", "no 'open=0' for something never read"


def test_list_does_not_create_a_database(tmp_data_dir):
    decisions.main(["list"])

    assert not storage.db_path().exists()


# --- text stays out of what was not asked for -------------------------------

def test_question_and_answer_are_printed_only_on_request(db, clock, capsys):
    decision = _ask(capsys, text=QUESTION + "\nsecond \x1b[31mline")
    decisions.main(["answer", decision, "--by", "milk", "--text", ANSWER])
    answered = capsys.readouterr().out

    decisions.main(["list", "--all"])
    hidden = capsys.readouterr().out
    decisions.main(["list", "--all", "--include-text"])
    shown = capsys.readouterr().out

    assert "canary" not in answered + hidden
    assert f"q: {QUESTION}↵second line\n" in shown, "one line, no escape codes"
    assert f"a: {ANSWER}\n" in shown


def test_events_carry_the_id_and_nothing_of_the_text(db, clock, capsys):
    decision = _ask(capsys)
    decisions.main(["answer", decision, "--by", "milk", "--text", ANSWER])

    rows = _events()

    assert [(r["kind"], r["message_id"]) for r in rows] == [
        ("decision_asked", decision), ("decision_answered", decision)]
    assert "canary" not in json.dumps(rows)
    assert "luffy" not in json.dumps(rows)
    assert not bootstrap.open_failure_trace().read(), "both events were accepted"


def test_an_event_that_cannot_be_recorded_does_not_undo_the_question(
    db, clock, capsys, monkeypatch,
):
    def refuse():
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(bootstrap, "open_existing_store", refuse)

    code = decisions.main(["ask", "--by", "luffy", "--text", QUESTION])

    assert code == WHOLE
    assert len(_stored()) == 1
    assert bootstrap.open_failure_trace().read().count == 1, "the lost event is counted"


# --- clock and entry points -------------------------------------------------

def test_the_system_clock_is_zone_aware():
    assert bootstrap.SystemClock().now().utcoffset() == timedelta(0)


def test_the_main_cli_forwards_to_the_inbox(monkeypatch):
    calls = []
    monkeypatch.setattr("os.execv", lambda path, argv: calls.append(argv[1:]))
    monkeypatch.setattr(sys, "argv", ["interagents", "decisions", "list", "--all"])

    interagents.main()

    assert calls == [[decisions.__file__, "list", "--all"]]


def test_the_script_runs_directly(db, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["decisions.py", "list"])
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(
        decisions._SKILL_DIR)])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(decisions.__file__, run_name="__main__")

    assert exit_info.value.code == WHOLE


def test_the_script_moves_into_the_runtime_venv(tmp_path, monkeypatch):
    python = tmp_path / ".olimpus" / "interagents" / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("INTERAGENTS_NO_REEXEC", raising=False)
    calls = []

    def record(path, argv):
        calls.append((path, argv[0]))
        raise SystemExit(0)

    monkeypatch.setattr("os.execv", record)

    with pytest.raises(SystemExit):
        runpy.run_path(decisions.__file__, run_name="__main__")

    assert calls == [(str(python), str(python))]
