"""What a reconnecting agent is owed, seen only through the bus.

Nothing here names the mechanism that finds the message, so these hold before
and after it changes.
"""

from __future__ import annotations

from tests.test_ack_and_zombies import _agent, _next
from tests.test_resend_and_expiry import (  # noqa: F401  (bus is a fixture)
    _leave,
    _no_msg,
    _store,
    bus,
    storage_now,
)


async def _owed_to_an_absent_agent(srv, port, token, **row):
    """A message filed under luffy's name against a session that is gone."""
    gone, gone_sid, _ = await _agent(port, token, "luffy")
    await _leave(srv, gone, gone_sid)
    _store(srv._store.connection, "owed01", session=gone_sid, **row)


async def _received(port, token, name):
    """Connect as `name`; every message id pushed to it, then hang up."""
    ws, sid, _ = await _agent(port, token, name)
    seen = []
    while (frame := await _no_msg(ws)) is not None:
        seen.append(frame["msg_id"])
    return ws, sid, seen


async def _connect_and_collect(srv, port, token, name):
    ws, sid, seen = await _received(port, token, name)
    await _leave(srv, ws, sid)
    return seen


class TestResendFollowsTheName:
    async def test_the_next_session_gets_it_once_and_the_one_after_does_not(self, bus):
        srv, port, token = bus
        await _owed_to_an_absent_agent(srv, port, token, created_at=storage_now())

        first = await _connect_and_collect(srv, port, token, "luffy")
        second = await _connect_and_collect(srv, port, token, "luffy")

        assert (first, second) == (["owed01"], [])

    async def test_another_agent_never_gets_it(self, bus):
        srv, port, token = bus
        await _owed_to_an_absent_agent(srv, port, token, created_at=storage_now())

        other = await _connect_and_collect(srv, port, token, "zoro")
        owner = await _connect_and_collect(srv, port, token, "luffy")

        assert (other, owner) == ([], ["owed01"])
