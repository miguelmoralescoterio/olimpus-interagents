"""«proceso vivo» in the listing carries the pid that backs it, so whoever reads
the line can check it with `ps -p`."""

from __future__ import annotations

import json
import os

import pytest
import websockets

from bin import identity, shared
from bin import list as list_cli

PAST = "2026-01-01T00:00:00+00:00"
DEAD_PID = 999_999_999
FIRST, SECOND = sorted((os.getpid(), os.getppid()))
DEAF = {"name": "nami", "state": "no_monitor", "waiting": 1, "since": PAST}


@pytest.fixture(autouse=True)
def own_data_dir(tmp_data_dir):
    return tmp_data_dir


def _running(key: int, name: str = "nami") -> None:
    identity.write(key, identity.Identity(name, f"sid-{key}", "claude"))


def _line(holders) -> str:
    lines = list_cli._warnings({"cannot_receive": [DEAF]}, holders=holders)
    return lines[0].split(";")[0]


def test_each_live_name_comes_with_every_process_that_backs_it():
    _running(SECOND)
    _running(FIRST)
    _running(DEAD_PID)

    assert identity.live_holders() == ({"nami": [FIRST, SECOND]}, True)


def test_a_process_of_another_name_or_a_dead_one_is_not_offered_as_evidence():
    _running(FIRST)
    _running(SECOND, "zoro")
    _running(DEAD_PID)

    assert _line(identity.live_holders()) == (
        f"NO RECIBE: nami (proceso vivo, sin monitor, PID {FIRST})")


@pytest.mark.parametrize("holders, evidence", [
    (({"nami": [11]}, True), "proceso vivo, sin monitor, PID 11"),
    (({"nami": [11, 22]}, True), "proceso vivo, sin monitor, PIDs 11, 22"),
    (({"nami": [11]}, False),
     "proceso vivo, sin monitor, PID 11, puede haber otros sin comprobar"),
    (({}, False), "proceso vivo, sin monitor, NO PUDE comprobar con qué PID"),
    (({}, True), "proceso vivo, sin monitor, ya no encuentro ese proceso"),
])
def test_the_line_says_exactly_what_could_be_checked(holders, evidence):
    assert _line(holders) == f"NO RECIBE: nami ({evidence})"


def test_only_the_claim_of_a_live_process_is_given_a_pid():
    lines = list_cli._warnings(
        {"cannot_receive": [{**DEAF, "state": "unconfirmed"}]},
        holders=({"nami": [11]}, True))

    assert lines[0].split(";")[0] == "NO RECIBE: nami (conectado pero no confirma)"


async def test_the_list_command_prints_the_pid_it_found(monkeypatch, capsys):
    replies = [
        {"op": "welcome"},
        {"op": "list_ok", "sessions": [], "receive_checked": True,
         "cannot_receive": [DEAF]},
    ]

    class Socket:
        async def send(self, _):
            pass

        async def recv(self):
            return json.dumps(replies.pop(0))

        async def close(self):
            pass

    async def connect(*_, **__):
        return Socket()

    monkeypatch.setenv("INTERAGENTS_PPID_OVERRIDE", "424242")
    monkeypatch.setattr(shared, "verify_server_identity", lambda host, port: True)
    monkeypatch.setattr(websockets, "connect", connect)
    session = shared.client_session_path(424242)
    shared.secure_dir(session.parent)
    session.write_text(json.dumps({
        "name": "milk", "session_id": "s1", "label": "claude", "listener_pid": 1,
        "port": 9, "token": "t", "nonce": "n",
    }))
    _running(FIRST)

    await list_cli._run(type("A", (), {"self": False})())

    assert f"nami (proceso vivo, sin monitor, PID {FIRST})" in capsys.readouterr().err
