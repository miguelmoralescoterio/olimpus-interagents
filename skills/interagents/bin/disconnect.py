"""Disconnect this session's listener, or (`--name`) another agent from the bus."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
import uuid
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

from bin import discover, shared


def _looks_like_interagents_client(pid: int) -> bool:
    try:
        import psutil
    except ImportError:
        return True
    try:
        cmd = " ".join(psutil.Process(pid).cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return False
    return "bin/client.py" in cmd or "interagents" in cmd


def disconnect(timeout: float = 3.0) -> int:
    state, state_path = discover.find_listener_state_with_path()
    if state is None:
        print("not connected")
        return 0
    try:
        pid = int(state.get("listener_pid", 0))
    except (TypeError, ValueError):
        pid = 0
    if pid <= 0 or not shared.safe_pid_alive(pid):
        discover.unlink_if_matches(state_path, state)
        print("not connected (stale state cleaned up)")
        return 0
    if not _looks_like_interagents_client(pid):
        print(f"refusing to terminate non-interagents process pid={pid}", file=sys.stderr)
        return 1
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        print(f"disconnect failed: {e}", file=sys.stderr)
        return 1

    deadline = time.time() + timeout
    while time.time() < deadline:
        if not shared.safe_pid_alive(pid):
            discover.unlink_if_matches(state_path, state)
            print(f"disconnected listener_pid={pid}")
            return 0
        time.sleep(0.1)
    print(f"disconnect requested for listener_pid={pid}")
    return 0


def disconnect_agent(name: str) -> int:
    """Ask the bus to drop `name`. No process is signalled."""
    if not shared.validate_name(name):
        print(f"invalid name: {name!r}", file=sys.stderr)
        return 2
    state = discover.find_listener_state()
    if state is None:
        print("not connected; connect before disconnecting another agent", file=sys.stderr)
        return 1
    host = state.get("host", "127.0.0.1")
    port = state.get("port", shared.DEFAULT_PORT)
    if not shared.verify_server_identity(host, port):
        print(f"server identity check failed ({host}:{port} not held by bin/server.py)",
              file=sys.stderr)
        return 1
    try:
        reply = asyncio.run(_request_disconnect(state, f"ws://{host}:{port}/", name))
    except Exception as e:
        reason = str(e) or "no detail"
        print(f"disconnect of {name!r} not confirmed: {type(e).__name__}: {reason}",
              file=sys.stderr)
        return 1
    return _report(name, reply)


async def _request_disconnect(state: dict, url: str, name: str) -> dict:
    """The server's answer, as a control connection of this session's listener."""
    import websockets

    timeout = shared.CLIENT_REPLY_TIMEOUT_S
    async with websockets.connect(
        url, max_size=shared.WS_FRAME_CAP, open_timeout=shared.CLIENT_CONNECT_TIMEOUT_S,
    ) as ws:
        await ws.send(json.dumps({
            "op": "hello", "session_id": str(uuid.uuid4()), "name": "", "label": "",
            "cwd": os.getcwd(), "pid": os.getpid(), "role": shared.Role.CONTROL.value,
            "for_session": state["session_id"], "nonce": state["nonce"],
            "token": state["token"],
        }))
        welcome = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        if welcome.get("op") != "welcome":
            return welcome
        await ws.send(json.dumps({"op": "disconnect_peer", "name": name}))
        return json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))


def _report(name: str, reply: dict) -> int:
    if reply.get("op") != "disconnected_ok":
        code = reply.get("code", "")
        print(f"error: {code}: {reply.get('message', '')}", file=sys.stderr)
        if code == shared.ErrorCode.UNKNOWN_OP:
            print("the running server predates disconnect --name", file=sys.stderr)
        return 1
    line = f"disconnected {name!r} (requested by {reply.get('by', '')!r})"
    if not reply.get("recorded"):
        line += " (not recorded in SQLite)"
    print(line)
    if reply.get("will_reconnect"):
        print("note: its listener predates the disconnect notice and will reconnect on its own")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="disconnect", description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--name",
        help="disconnect this agent from the bus; omit to stop this session's listener",
    )
    args = parser.parse_args(argv)
    # `is None`, not falsiness: an empty --name must never mean "disconnect me".
    return disconnect() if args.name is None else disconnect_agent(args.name)


if __name__ == "__main__":
    sys.exit(main())
