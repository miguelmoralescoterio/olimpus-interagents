"""Fail-closed isolation between the test suite and the live local bus.

The live bus keeps its token and database under the real user's home and
listens on `LIVE_PORT`. `activate()` moves HOME and the data dir into a
throwaway directory, refuses live-port sockets in this process, refuses child
processes that would reach the live state or port, and refuses to signal any
process the suite did not start (a listener's `disconnect` kills by pid).

The signal guard covers this process only: a child script is held by its
isolated data dir, where no live listener is recorded.
"""

from __future__ import annotations

import os
import pwd
import re
import socket
import subprocess
import tempfile
from functools import wraps
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

import psutil

LIVE_PORT = 9474
DATA_DIR_VAR = "INTERAGENTS_DATA_DIR"
PORT_VARS = ("INTERAGENTS_PORT", "CLAUDE_PLUGIN_OPTION_PORT")
LEAKY_VARS = (
    "INTERAGENTS_HOST",
    "INTERAGENTS_NAME",
    "INTERAGENTS_LABEL",
    "INTERAGENTS_PPID_OVERRIDE",
    "INTERAGENTS_IDLE_MINUTES",
    "INTERAGENTS_SQLITE_ENABLED",
    "CLAUDE_PLUGIN_OPTION_IDLE_SHUTDOWN_MINUTES",
    "CLAUDE_PLUGIN_ROOT",
)
LISTENER_SCRIPTS = (
    "client.py", "server.py", "watchdog.py", "bin.client", "bin.server", "bin.watchdog",
)
LIVE_PORT_RE = re.compile(rf"(?<!\d){LIVE_PORT}(?!\d)")


class IsolationError(RuntimeError):
    """The test run could reach the live bus."""


def real_home() -> Path:
    """Home from the password database, immune to a rewritten HOME."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def live_data_dir() -> Path:
    return real_home() / ".olimpus" / "interagents"


def _overlaps(path: Path, other: Path) -> bool:
    """Case-insensitive on purpose: macOS volumes ignore case, so refusing a
    differently-cased spelling of the live dir only errs on the safe side."""
    a, b = str(path).casefold(), str(other).casefold()
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


def require_isolated(env: Mapping[str, str]) -> None:
    home = env.get("HOME")
    if not home:
        raise IsolationError("HOME is unset; it would resolve to the real home")
    resolved_home = Path(home).resolve()
    if resolved_home == real_home():
        raise IsolationError("HOME points at the real home")
    for name in PORT_VARS:
        if env.get(name) == str(LIVE_PORT):
            raise IsolationError(f"{name} points at the live port {LIVE_PORT}")
    default_dir = resolved_home / ".olimpus" / "interagents"
    data_dir = Path(env.get(DATA_DIR_VAR) or default_dir).resolve()
    if _overlaps(data_dir, live_data_dir()):
        raise IsolationError(f"data dir {data_dir} overlaps the live bus state")


def require_safe_command(args: object) -> None:
    words = [str(a) for a in args] if isinstance(args, (list, tuple)) else str(args).split()
    if any(LIVE_PORT_RE.search(word) for word in words):
        raise IsolationError(f"child process targets the live port {LIVE_PORT}")
    launches_listener = any(Path(w).name in LISTENER_SCRIPTS for w in words)
    if launches_listener and not any(w.split("=")[0] == "--port" for w in words):
        raise IsolationError("bus process launched without --port would use the live port")


def require_safe_address(address: object) -> None:
    if isinstance(address, Sequence) and len(address) >= 2 and address[1] == LIVE_PORT:
        raise IsolationError(f"socket targets the live port {LIVE_PORT}")


def _guard_address(method):
    @wraps(method)
    def guarded(sock, address):
        require_safe_address(address)
        return method(sock, address)

    return guarded


def guard_sockets(socket_cls: type) -> None:
    for name in ("bind", "connect", "connect_ex"):
        setattr(socket_cls, name, _guard_address(getattr(socket_cls, name)))


SPAWNED: set[int] = set()


def _runs_isolated(pid: int) -> bool:
    """Whether `pid` was started with a throwaway HOME (a daemonized grandchild)."""
    try:
        home = psutil.Process(pid).environ().get("HOME")
    except psutil.NoSuchProcess:
        return True  # nothing to hit; the signal call reports it itself
    except (psutil.Error, OSError):
        return False
    return bool(home) and Path(home).resolve() != real_home()


def require_safe_signal(pid: int, signum: int) -> None:
    if signum == 0:
        return
    # Never the runner or its parent, whatever their environment says.
    ours = pid > 0 and pid not in (os.getpid(), os.getppid())
    if ours and (pid in SPAWNED or _runs_isolated(pid)):
        return
    raise IsolationError(f"signal {signum} to pid {pid}, which the suite did not start")


def guard_signals(os_module) -> None:
    original = os_module.kill

    @wraps(original)
    def guarded(pid, signum):
        require_safe_signal(pid, signum)
        return original(pid, signum)

    os_module.kill = guarded


def guard_subprocesses(popen_cls: type) -> None:
    original = popen_cls.__init__

    @wraps(original)
    def guarded(self, args, *rest, **kwargs):
        env = kwargs.get("env")
        require_isolated(os.environ if env is None else env)
        require_safe_command(args)
        original(self, args, *rest, **kwargs)
        if getattr(self, "pid", None):
            SPAWNED.add(self.pid)

    popen_cls.__init__ = guarded


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def isolate_environment(env: MutableMapping[str, str], root: Path) -> None:
    """Point `env` at a throwaway home, data dir and port under `root`."""
    home = root / "home"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in LEAKY_VARS:
        env.pop(name, None)
    env["HOME"] = str(home)
    env[DATA_DIR_VAR] = str(root / "data")
    port = str(_free_port())
    for name in PORT_VARS:
        env[name] = port
    env["INTERAGENTS_NO_REEXEC"] = "1"


def activate() -> Path:
    """Isolate this process and its children, or raise before any test runs."""
    root = Path(tempfile.mkdtemp(prefix="interagents-tests-")).resolve()
    isolate_environment(os.environ, root)
    require_isolated(os.environ)
    guard_sockets(socket.socket)
    guard_subprocesses(subprocess.Popen)
    guard_signals(os)
    return root
