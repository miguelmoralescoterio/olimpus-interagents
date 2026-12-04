"""List connected agent sessions, then exit. role=control."""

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
from datetime import datetime, timezone

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import websockets

from bin import shared, discover, identity

# The listing arrived but may not be everybody. Not 0, so a script cannot take it
# for the whole picture; not 2, which argparse uses for a bad command line.
EXIT_PARTIAL = 3


_DEAF = {
    "no_monitor": "proceso vivo, sin monitor",
    "unconfirmed": "conectado pero no confirma",
}
# Not proven deaf, so they never share the NO RECIBE prefix.
_NOT_DEAF = {
    "ended": ("SESIÓN TERMINADA", "su sesión terminó"),
    "unknown": ("NO SE SABE", "sin proceso conocido"),
}
_STALE = "stale"
# What identity.live_holders() returns: pids per name, and whether it saw them all.
_Holders = tuple[dict[str, list[int]], bool]


def _owed(entry: dict) -> str:
    return f"{entry['waiting']} mensajes esperando desde hace {_format_since(entry['since'])}"


def _backing(name: str, holders: _Holders) -> str:
    """The pids behind «proceso vivo», so the claim can be checked with `ps -p`."""
    by_name, complete = holders
    pids = by_name.get(name)
    if not pids:
        return "ya no encuentro ese proceso" if complete else "NO PUDE comprobar con qué PID"
    found = f"PID{'s' if len(pids) > 1 else ''} {', '.join(map(str, pids))}"
    return found if complete else f"{found}, puede haber otros sin comprobar"


def _why_deaf(entry: dict, holders: _Holders) -> str:
    why = _DEAF.get(entry["state"], entry["state"])
    if entry["state"] != "no_monitor":
        return why
    return f"{why}, {_backing(entry['name'], holders)}"


def _deaf_lines(entries: list[dict], holders: _Holders) -> list[str]:
    # A state this build does not know is shown as deaf rather than dropped.
    return [
        f"NO RECIBE: {e['name']} ({_why_deaf(e, holders)}); {_owed(e)}"
        for e in entries if e["state"] not in _NOT_DEAF and e["state"] != _STALE
    ]


def _absent_lines(entries: list[dict], show_stale: bool) -> list[str]:
    lines = []
    for e in entries:
        if e["state"] in _NOT_DEAF:
            prefix, why = _NOT_DEAF[e["state"]]
            lines.append(f"{prefix}: {e['name']} ({why}); {_owed(e)}")
    stale = [e for e in entries if e["state"] == _STALE]
    if stale:
        waiting = sum(e["waiting"] for e in stale)
        who = (": " + ", ".join(e["name"] for e in stale)) if show_stale else " (--all los nombra)"
        lines.append(
            f"SIN DATOS: {len(stale)} nombres sin actividad en 7 días tienen {waiting} "
            f"mensajes esperando; no se sabe si existen{who}")
    return lines


def _warnings(
    resp: dict, show_stale: bool = False, holders: _Holders = ({}, False),
) -> list[str]:
    """What the table cannot say by itself. Printed to stderr: scripts read the
    first column of stdout as agent names."""
    lines = []
    missing = resp.get("missing") or []
    if missing:
        who = ", ".join(
            f"{m['name']} ({m['reason']}, {m['gone_seconds']}s ago)" for m in missing
        )
        lines.append(f"PARCIAL: faltan {who}")
    if resp.get("warming_up"):
        lines.append("PARCIAL: el servidor acaba de arrancar; pueden faltar agentes")
    entries = resp.get("cannot_receive") or []
    lines += _deaf_lines(entries, holders)
    if resp.get("receive_checked") is False:
        lines.append("NO PUDE comprobar quién no está recibiendo")
    for s in resp.get("sessions", []):
        if s.get("unanswered"):
            lines.append(
                f"SIN LEER: {s.get('name')} tiene {s['unanswered']} mensajes sin responder "
                f"desde hace {_format_since(s.get('unanswered_since', ''))} "
                "y no ha enviado nada desde entonces"
            )
    if resp.get("processes_checked") is False:
        lines.append("NO PUDE comprobar qué procesos siguen vivos")
    return lines + _absent_lines(entries, show_stale)


def _format_since(iso: str) -> str:
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return "?"
    delta = datetime.now(tz=timezone.utc) - t
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    return f"{secs // 3600}h"


async def _run(args) -> int:
    state, state_path = discover.find_listener_state_with_path()
    if state is None:
        if args.self:
            print("not connected")
            return 0
        print("not connected; run /interagents in this AI agent session first",
              file=sys.stderr)
        return 1

    if args.self:
        listener_pid = state.get("listener_pid", 0)
        alive = shared.safe_pid_alive(int(listener_pid)) if listener_pid else False
        if not alive:
            # Stale state: listener process is gone. TOCTOU-safe cleanup —
            # don't delete a fresh state written by a reconnected listener.
            discover.unlink_if_matches(state_path, state)
            print("not connected (stale state cleaned up)")
            return 0
        print(f"name={state.get('name', '') or '(unnamed)'}")
        print(f"session_id={state['session_id']}")
        print(f"listener_pid={listener_pid}")
        print(f"host={state.get('host', '127.0.0.1')}")
        print(f"port={state.get('port', shared.DEFAULT_PORT)}")
        return 0

    host = state.get("host", "127.0.0.1")
    port = state.get("port", shared.DEFAULT_PORT)
    token = state["token"]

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
            "for_session": state["session_id"],
            "nonce": state["nonce"],
            "token": token,
        }))
        try:
            welcome_raw = await asyncio.wait_for(
                ws.recv(), timeout=shared.CLIENT_REPLY_TIMEOUT_S)
        except asyncio.TimeoutError:
            print(f"server did not answer hello within {shared.CLIENT_REPLY_TIMEOUT_S:g}s",
                  file=sys.stderr)
            return 1
        welcome = json.loads(welcome_raw)
        if welcome.get("op") == "error":
            code = welcome.get("code", "")
            if code in (shared.ErrorCode.UNKNOWN_PEER, shared.ErrorCode.UNAUTHORIZED):
                discover.unlink_if_matches(state_path, state)
                print("not connected; run /interagents in this AI agent session first",
                      file=sys.stderr)
                return 1
            print(f"hello error: {code}", file=sys.stderr)
            return 1
        await ws.send(json.dumps({"op": "list"}))
        try:
            resp_raw = await asyncio.wait_for(
                ws.recv(), timeout=shared.CLIENT_REPLY_TIMEOUT_S)
        except asyncio.TimeoutError:
            print(f"server did not answer list within {shared.CLIENT_REPLY_TIMEOUT_S:g}s",
                  file=sys.stderr)
            return 1
        resp = json.loads(resp_raw)
        if resp.get("op") != "list_ok":
            print(f"unexpected response: {resp}", file=sys.stderr)
            return 1
        print(f"{'NAME':<24} {'LABEL':<24} {'CWD':<40} {'SINCE':<8} ID")
        deaf = {d["name"] for d in resp.get("cannot_receive") or []
                if d["state"] not in _NOT_DEAF and d["state"] != _STALE}
        for s in resp["sessions"]:
            name = s.get("name", "") or "(unnamed)"
            label = s.get("label", "")
            cwd = s.get("cwd", "")
            if len(cwd) > 38:
                cwd = "…" + cwd[-37:]
            since = _format_since(s.get("since", ""))
            sid = s.get("session_id", "")[:8]
            print(f"{name:<24} {label:<24} {cwd:<40} {since:<8} {sid}"
                  + (" NO-RECIBE" if name in deaf else ""))
        if "receive_checked" not in resp:
            print("NO PUDE comprobar quién no está recibiendo: el servidor es de una "
                  "versión anterior", file=sys.stderr)
        sys.stdout.flush()
        for line in _warnings(resp, getattr(args, "all", False), identity.live_holders()):
            print(line, file=sys.stderr)
    finally:
        await ws.close()
    return EXIT_PARTIAL if resp.get("partial") else 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self", action="store_true",
                        help="print only this session's status")
    parser.add_argument("--all", action="store_true",
                        help="name the agents with no activity in 7 days")
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    try:
        import websockets  # noqa: F401
    except ImportError:
        print("dependencies missing — run /interagents install-deps", file=sys.stderr)
        sys.exit(1)
    sys.exit(main())
