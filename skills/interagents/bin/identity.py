"""Who this agent session is on the bus, kept after its monitor dies.

The listener's state file goes away with the listener. This one stays, so that a
host hook can still look for the session's mail, and so that a session whose
monitor expired cannot start signing as somebody else.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from bin import shared


class IdentityUnreadable(RuntimeError):
    """There is an identity file and it cannot be understood: not the same as none."""


@dataclass(frozen=True)
class Identity:
    name: str
    session_id: str
    label: str = ""
    port: int = shared.DEFAULT_PORT


def _path(key: int) -> Path:
    return shared.clients_dir() / f"{key}.identity"


def _started(pid: int) -> float | None:
    try:
        import psutil

        return psutil.Process(pid).create_time()
    except Exception:
        return None


def write(key: int, identity: Identity) -> None:
    shared.secure_dir(shared.clients_dir())
    path = _path(key)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps({
        "name": identity.name, "session_id": identity.session_id,
        "label": identity.label, "port": identity.port, "started": _started(key),
    }))
    shared.secure_file(partial)
    os.replace(partial, path)


def read(key: int) -> Identity | None:
    """None when this session never joined, or the file is from an earlier
    process that had the same pid."""
    try:
        data = json.loads(_path(key).read_text())
        identity = Identity(
            str(data["name"]), str(data["session_id"]), str(data["label"]), int(data["port"]))
        started = data["started"]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise IdentityUnreadable(type(e).__name__) from e
    now = _started(key)
    if started is not None and now is not None and started != now:
        return None
    return identity


def forget(key: int) -> None:
    _path(key).unlink(missing_ok=True)


def current() -> Identity | None:
    key = shared.own_session_key()
    return None if key is None else read(key)


def live_names() -> tuple[set[str], bool]:
    """Names whose agent process is running, and whether that could be checked
    for all of them."""
    holders, complete = live_holders()
    return set(holders), complete


def live_holders() -> tuple[dict[str, list[int]], bool]:
    """Each running name with the pids that back it, and whether every process
    could be checked."""
    holders: dict[str, list[int]] = {}
    complete = shared.can_see_process_tree()
    try:
        files = [p for p in shared.clients_dir().iterdir() if p.suffix == ".identity"]
    except FileNotFoundError:
        return holders, complete
    except OSError:
        return holders, False
    for path in files:
        try:
            key = int(path.stem)
            who = read(key) if shared.safe_pid_alive(key) else None
        except (ValueError, IdentityUnreadable):
            complete = False
            continue
        if who is not None:
            holders.setdefault(who.name, []).append(key)
    return {name: sorted(pids) for name, pids in holders.items()}, complete


def other_holder(name: str) -> bool:
    """Another session of this machine has a live listener under `name`."""
    mine = shared.client_session_path(shared.resolve_listener_key())
    for path in shared.clients_dir().glob("*.session"):
        if path == mine:
            continue
        try:
            state = json.loads(path.read_text())
            if state.get("name") == name and shared.safe_pid_alive(int(state["listener_pid"])):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False
