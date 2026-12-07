"""A session is only ever itself: with no listener of its own it gets no answer,
never the identity of another session of the machine (OLIMPUSSW-1675)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os

import pytest

from bin import discover, drain, identity, shared
from bin import list as list_cli
from bin import send as send_cli

OWN_KEY = 900001
LAUNCHD = 1
ALIEN = "interagents-supervisor"


def _plant(key: int, name: str) -> None:
    """A listener that looks alive, as the one launchd keeps for the supervisor."""
    shared.secure_dir(shared.clients_dir())
    shared.client_session_path(key).write_text(json.dumps({
        "name": name, "session_id": f"sid-{name}", "nonce": "n", "token": "t",
        "listener_pid": os.getpid(), "port": shared.DEFAULT_PORT,
    }))


@pytest.fixture
def alien_sessions(tmp_data_dir, monkeypatch):
    """Other sessions' state on this process's own ancestors and on pid 1."""
    monkeypatch.delenv("INTERAGENTS_PPID_OVERRIDE", raising=False)
    for key in (os.getpid(), os.getppid(), LAUNCHD):
        _plant(key, ALIEN)


@pytest.fixture(params=["agent without a monitor", "orphan under launchd"])
def without_listener(request, alien_sessions, monkeypatch):
    if request.param == "orphan under launchd":
        monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: -1)
        monkeypatch.setattr(os, "getppid", lambda: LAUNCHD)
    else:
        monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: OWN_KEY)


def _self_report(capsys) -> str:
    args = argparse.Namespace(all=False)
    args.self = True  # `self=` would collide with Namespace.__init__
    assert asyncio.run(list_cli._run(args)) == 0
    return capsys.readouterr().out


def test_self_says_not_connected_instead_of_naming_another_session(without_listener, capsys):
    assert _self_report(capsys) == "not connected\n"


def test_send_refuses_instead_of_signing_as_another_session(without_listener, capsys):
    args = argparse.Namespace(
        to="milk", all=False, text="hola", in_reply_to_message_id=None)

    assert asyncio.run(send_cli._run(args)) == 1

    assert capsys.readouterr().err.startswith("not connected;")


def test_drain_does_not_read_the_mail_of_another_session(without_listener, capsys):
    assert drain.drain(limit=5) == 1

    out = capsys.readouterr()
    assert (out.out, out.err.startswith("not connected;")) == ("", True)


def test_self_names_the_session_that_asks_among_others(alien_sessions, monkeypatch, capsys):
    monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: OWN_KEY)
    _plant(OWN_KEY, "killua")

    assert _self_report(capsys).splitlines()[:2] == ["name=killua", "session_id=sid-killua"]
    assert discover.find_listener_state_with_path()[1] == shared.client_session_path(OWN_KEY)


def test_a_process_under_launchd_does_not_inherit_the_kept_identity(
        tmp_data_dir, monkeypatch):
    monkeypatch.delenv("INTERAGENTS_PPID_OVERRIDE", raising=False)
    monkeypatch.setattr(shared, "find_agent_ancestor_pid", lambda: -1)
    monkeypatch.setattr(os, "getppid", lambda: LAUNCHD)
    identity.write(LAUNCHD, identity.Identity(ALIEN, "sid"))

    assert identity.current() is None
