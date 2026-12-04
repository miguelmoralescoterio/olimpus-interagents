"""Send a single message to one session, then exit. role=control."""

from __future__ import annotations

# Bootstrap: re-exec under the project's isolated venv if it exists.
import os
import sys
from pathlib import Path
_VENV = Path.home() / ".olimpus" / "interagents" / "venv"
_VENV_PY = _VENV / "bin" / "python"
if (not os.environ.get("INTERAGENTS_NO_REEXEC")
        and _VENV_PY.is_file()
        and Path(sys.prefix).resolve() != _VENV.resolve()):
    os.execv(str(_VENV_PY), [str(_VENV_PY), *sys.argv])

import argparse
import asyncio
import json
import uuid

# Allow running as a script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import websockets

from bin import shared, discover


async def _run(args) -> int:
    state, state_path = discover.find_listener_state_with_path()
    if state is None:
        print("not connected; run /interagents in this AI agent session first",
              file=sys.stderr)
        return 1

    host = state.get("host", "127.0.0.1")
    port = state.get("port", shared.DEFAULT_PORT)
    token = state["token"]
    for_session = state["session_id"]
    nonce = state["nonce"]

    if not shared.verify_server_identity(host, port):
        print(f"server identity check failed ({host}:{port} not held by bin/server.py)",
              file=sys.stderr)
        return 1

    try:
        ws = await websockets.connect(
            f"ws://{host}:{port}/", max_size=shared.WS_FRAME_CAP,
            open_timeout=shared.CLIENT_CONNECT_TIMEOUT_S,
        )
    except (OSError, asyncio.TimeoutError) as e:
        print(f"connect failed: {str(e) or 'timed out'}", file=sys.stderr)
        return 1

    try:
        await ws.send(json.dumps({
            "op": "hello",
            "session_id": str(uuid.uuid4()),
            "name": "",
            "label": "",
            "cwd": os.getcwd(),
            "pid": os.getpid(),
            "role": shared.Role.CONTROL.value,
            "for_session": for_session,
            "nonce": nonce,
            "token": token,
            "capabilities": list(shared.SENDER_CAPABILITIES),
        }))
        try:
            welcome = json.loads(await asyncio.wait_for(
                ws.recv(), timeout=shared.CLIENT_REPLY_TIMEOUT_S))
        except asyncio.TimeoutError:
            print(f"server did not answer hello within {shared.CLIENT_REPLY_TIMEOUT_S:g}s",
                  file=sys.stderr)
            return 1
        if welcome.get("op") == "error":
            code = welcome.get("code", "")
            if code in (shared.ErrorCode.UNKNOWN_PEER, shared.ErrorCode.UNAUTHORIZED):
                # Stale state file: listener referenced no longer registered.
                # TOCTOU-safe: only unlink if the file still has the same
                # session_id+nonce as we read; otherwise a fresh listener has
                # written new state between our read and now.
                discover.unlink_if_matches(state_path, state)
                print("not connected; run /interagents in this AI agent session first",
                      file=sys.stderr)
                return 1
            print(f"hello error: {code} {welcome.get('message', '')}",
                  file=sys.stderr)
            return 1

        op = "broadcast" if args.all else "send"
        payload = {"op": op, "text": args.text}
        if args.in_reply_to_message_id:
            payload["in_reply_to_message_id"] = args.in_reply_to_message_id
        if not args.all:
            payload["to"] = args.to
        await ws.send(json.dumps(payload))
        return await _report_outcome(ws, acks_supported(welcome), args)
    finally:
        await ws.close()


def acks_supported(welcome: dict) -> bool:
    return shared.CAP_ACCEPTED in (welcome.get("capabilities") or [])


async def _next_outcome(ws, timeout: float) -> dict | None:
    """First frame that settles the send; unrelated bus events are skipped."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        try:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=remaining))
        except asyncio.TimeoutError:
            return None
        if frame.get("op") in OUTCOME_OPS:
            return frame


OUTCOME_OPS = ("accepted", "queued", "error")


async def _report_outcome(ws, acks: bool, args=None) -> int:
    """A server that supports `accepted` always answers, so silence means the
    delivery is unknown and is reported as a failure. A legacy server answers
    only on failure, so silence there keeps meaning success."""
    timeout = shared.CLIENT_REPLY_TIMEOUT_S if acks else shared.LEGACY_ERROR_WAIT_S
    frame = await _next_outcome(ws, timeout)
    if frame is None:
        if acks:
            print(f"no acknowledgement from the server within {timeout:g}s; "
                  "delivery status unknown", file=sys.stderr)
            return 1
        return 0
    if args is not None and frame["op"] == "error":
        # For callers that run `_run` in process and must tell refusals apart.
        args.error_code = frame.get("code", "")
    code, out, err = describe_outcome(frame)
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    return code


def describe_outcome(frame: dict) -> tuple[int, str, str]:
    """(exit code, stdout line, stderr line) for a settling frame."""
    if frame["op"] == "queued":
        return 0, (f"queued: {frame.get('to', '')} is offline; "
                   f"msg={frame.get('msg_id', '')} delivered on reconnect"), ""
    if frame["op"] == "accepted":
        return 0, _describe_accepted(frame), ""
    msg = f"error: {frame.get('code', '')}: {frame.get('message', '')}"
    if "matches" in frame:
        msg += f" (matches: {', '.join(frame['matches'])})"
    if "candidates" in frame:
        msg += f" (try: {', '.join(frame['candidates'])})"
    return 1, "", msg


def _describe_accepted(frame: dict) -> str:
    line = (f"accepted: msg={frame.get('msg_id', '')} to={frame.get('to', '')} "
            f"state={frame.get('state', '')}")
    if "recipients" in frame:
        line += f" reached={frame.get('reached', 0)}/{frame['recipients']}"
    if not frame.get("persisted", False):
        line += " (not stored in SQLite)"
    return line


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--to", help="target name or short session_id (omit with --all)")
    parser.add_argument("--all", action="store_true", help="broadcast to all other sessions")
    parser.add_argument("--text", required=True)
    parser.add_argument("--in-reply-to-message-id", default=None,
                        help="message id this message replies to")
    args = parser.parse_args()
    if not args.all and not args.to:
        parser.error("--to required unless --all")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    try:
        import websockets  # noqa: F401
    except ImportError:
        print("dependencies missing — run /interagents install-deps", file=sys.stderr)
        sys.exit(1)
    sys.exit(main())
