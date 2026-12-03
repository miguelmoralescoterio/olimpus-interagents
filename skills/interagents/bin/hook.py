"""Host hook: delivery that does not depend on a live monitor.

Wire it to SessionStart and UserPromptSubmit (delivery) and SessionEnd (the
session is over). `Stop` is not the end of a session: it fires after every turn.

A hook runs when the host decides. An idle session is not woken: this is delivery
at the next turn, not immediate delivery.

Delivery always exits 0 and prints on stdout, because that is what reaches the
turn; whatever cannot be checked is said there, never reported as no messages.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_VENV = Path.home() / ".olimpus" / "interagents" / "venv"
_VENV_PY = _VENV / "bin" / "python"
if (not os.environ.get("INTERAGENTS_NO_REEXEC")
        and _VENV_PY.is_file()
        and Path(sys.prefix).resolve() != _VENV.resolve()):
    os.execv(str(_VENV_PY), [str(_VENV_PY), *sys.argv])

_SKILL_DIR = Path(__file__).resolve().parent.parent
if str(_SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(_SKILL_DIR))

import argparse
import json
from datetime import datetime, timezone

from bin import bootstrap, discover, hooknotice, identity, policy, shared

_BIN = Path(__file__).resolve().parent
# `clear` and `resume` end a conversation, not the process that is on the bus.
_NOT_THE_END = frozenset({"clear", "resume"})
LIVE_MONITOR = "live_monitor"


def _payload() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _who() -> tuple[identity.Identity | None, bool]:
    """(who this session is, is its listener alive)."""
    state = discover.find_listener_state()
    if state is not None:
        who = identity.Identity(
            str(state.get("name", "")), str(state.get("session_id", "")),
            str(state.get("label", "")), int(state.get("port") or shared.DEFAULT_PORT))
        return who, shared.safe_pid_alive(int(state.get("listener_pid") or 0))
    return identity.current(), False


def _server_up(port: int) -> bool:
    return shared.verify_server_identity("127.0.0.1", port)


def _pending(who: identity.Identity) -> list:
    store = bootstrap.open_existing_store()
    if store is None:
        raise LookupError("no hay base de mensajes o la persistencia está apagada")
    try:
        return store.pending_inbox(
            session_id=who.session_id, name=who.name,
            now=datetime.now(tz=timezone.utc).isoformat(), limit=hooknotice.LIMIT + 1)
    finally:
        store.close()


def _delivery(event: str) -> list[str]:
    who, alive = _who()
    if who is None:
        if event != "SessionStart":
            return []
        return [f"{hooknotice.PREFIX} activo; esta sesión no está conectada al bus."]
    server_up = _server_up(who.port)
    agent = policy.infer_agent(who.label, who.name)
    if alive and policy.receive_strategy_for(agent) != LIVE_MONITOR:
        return [f"{hooknotice.PREFIX} Este host no ve el listener: revise con "
                f"`python3 {_BIN}/drain.py`."]
    if alive:
        return [] if server_up else [
            hooknotice.unchecked("hay monitor pero el servidor del bus no responde")]
    if identity.other_holder(who.name):
        return [f"{hooknotice.PREFIX} El nombre {who.name} lo tiene ahora otra sesión; "
                "esta no está recibiendo."]
    return hooknotice.without_monitor(
        name=who.name, rows=_pending(who), bin_dir=str(_BIN), server_up=server_up)


def _session_end() -> int:
    who, _ = _who()
    if who is None:
        return 0
    store = bootstrap.open_existing_store()
    if store is None:
        raise LookupError("no message store")
    try:
        store.mark_session_ended(
            name=who.name, session_id=who.session_id,
            at=datetime.now(tz=timezone.utc).isoformat())
        bootstrap.open_event_recorder(store).record(
            "session_ended", agent=who.name, session_id=who.session_id)
    finally:
        store.close()
    identity.forget(shared.resolve_listener_key())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hook", description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--event", default="", help="overrides hook_event_name from stdin")
    args = parser.parse_args(argv)
    event = args.event
    try:
        payload = _payload()
        event = event or str(payload.get("hook_event_name") or "")
        if event == "SessionEnd":
            if str(payload.get("reason") or "") in _NOT_THE_END:
                return 0
            return _session_end()
        for line in _delivery(event):
            print(line)
        return 0
    except Exception as e:
        reason = str(e) if isinstance(e, LookupError) else type(e).__name__
        if event == "SessionEnd":
            # Nothing reaches the turn any more; a failing exit shows it to the user.
            print(f"interagents: the end of the session was not recorded: {reason}",
                  file=sys.stderr)
            return 1
        print(hooknotice.unchecked(reason))
        return 0


if __name__ == "__main__":
    sys.exit(main())
