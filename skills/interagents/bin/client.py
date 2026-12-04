"""Long-lived per-session client. Stdout = notifications to AI agent."""

from __future__ import annotations

# Bootstrap: re-exec under the project's isolated venv if it exists,
# so we use isolated deps (websockets, psutil) rather than the user's
# system/user-level Python. Tests opt out via INTERAGENTS_NO_REEXEC=1.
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
import atexit
import errno
import fcntl
import json
import logging
import random
import secrets
import signal
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Optional

import websockets

# Allow running as a script.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bin import identity, shared, spawn

log = logging.getLogger("interagents.client")

SHOWN_IDS_CAP = 500


def _print_line(line: str) -> None:
    """Emit a single notification line to stdout, flushed."""
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _format_msg(msg: dict) -> str:
    sanitized = shared.sanitize_for_stdout(msg.get("text", ""))
    truncated, was_truncated, full_len = shared.truncate_for_stdout(sanitized)
    from_name = msg.get("from_name") or msg.get("from", "?")[:8]
    from_label = msg.get("from_label", "")
    msg_id = msg.get("msg_id", "")
    label_part = f' "{from_label}"' if from_label else ""
    if msg.get("queued"):
        label_part += " queued"
    if was_truncated:
        prefix = f'[interagents msg={msg_id} from="{from_name}"{label_part} truncated={full_len}]'
    else:
        prefix = f'[interagents msg={msg_id} from="{from_name}"{label_part}]'
    return f"{prefix} {truncated}"


def _format_truncation_pointer(msg_id: str, full_len: int) -> str:
    log_path = shared.messages_log_path()
    return f"[interagents msg={msg_id} cont] full text {full_len} bytes at {log_path}"


def _write_session_state(ppid: int, state: dict) -> None:
    """Atomic write: create a sibling tempfile, fchmod 0600, fsync, then
    os.replace. This prevents helpers from observing a partially-written
    state file (the previous direct `write_text` was non-atomic).
    """
    import tempfile
    shared.secure_dir(shared.clients_dir())
    path = shared.client_session_path(ppid)
    parent = path.parent
    fd, tmp_path = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(parent),
    )
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(state) + "\n").encode("utf-8"))
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp_path, str(path))
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _delete_session_state(ppid: int) -> None:
    """Best-effort cleanup of `.session` on graceful exit. SIGKILL bypasses
    atexit; helpers handle that case via the `unknown_peer` path.

    Note: the `.lock` file is NOT unlinked here (`clientsweep` does it, only for
    a dead key and holding the lock). flock is fd-scoped
    and the kernel releases it when the process dies; the file can stay on
    disk indefinitely. Unlinking it would create a TOCTOU window where a
    new client's flock applies to a different inode than another concurrent
    actor's flock attempt — which can lead to two clients both holding "the
    lock" on different inodes for the same path.
    """
    try:
        shared.client_session_path(ppid).unlink()
    except OSError:
        pass


def _cursor_path(session_id: str) -> Path:
    safe_id = "".join(ch for ch in session_id if ch.isalnum() or ch == "-")[:64]
    return shared.clients_dir() / f"{safe_id}.cursor"


def _init_drain_cursor(session_id: str) -> None:
    """Start log-based drains at the current end of messages.log.

    The websocket listener remains the real-time delivery path. The cursor is
    only for hosts that need to poll between turns, so it should not replay old
    messages that predate this listener session.
    """
    try:
        shared.secure_dir(shared.clients_dir())
        log_path = shared.messages_log_path()
        pos = log_path.stat().st_size if log_path.exists() else 0
        path = _cursor_path(session_id)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(f"{pos}\n")
        shared.secure_file(tmp)
        os.replace(tmp, path)
    except OSError:
        pass


def _remember_identity(ppid: int, who: identity.Identity) -> None:
    """What the host hooks use once this listener is gone."""
    try:
        identity.write(ppid, who)
    except OSError as e:
        _print_line(
            f"[interagents] hooks will not deliver after this monitor ends: {type(e).__name__}")


def _resolve_ppid() -> int:
    """Resolve the state-file key (also the dedup-lock key) for this listener.

    Delegates to shared.resolve_listener_key, which prefers the CC main process
    pid in real AI agent so helper CLIs (run from a *different* Bash
    subshell than the monitor) can find the same key.
    """
    return shared.resolve_listener_key()


def _acquire_ppid_lock(ppid: int) -> Optional[int]:
    """Return an open fd holding an exclusive lock for this ppid, or None if already held."""
    shared.secure_dir(shared.clients_dir())
    lock_path = shared.client_lock_path(ppid)
    while True:
        fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            if e.errno in (errno.EAGAIN, errno.EACCES):
                return None
            raise
        # The sweep of `clients/` may have deleted the file between open and
        # lock: a lock on an unlinked inode would exclude nobody.
        if _is_the_file_at(fd, lock_path):
            return fd
        os.close(fd)


def _is_the_file_at(fd: int, path: Path) -> bool:
    try:
        return os.fstat(fd).st_ino == os.stat(path).st_ino
    except FileNotFoundError:
        return False


def _read_existing_session_state(ppid: int) -> Optional[dict]:
    """Read the existing listener's session-state file. Used when our
    flock acquire fails so the caller can embed the existing
    connection's identity (name, listener_pid, session_id) in the
    'already running' error message — saves a follow-up `list.py --self`
    round-trip in the skill's connect flow."""
    try:
        path = shared.client_session_path(ppid)
        if not path.exists():
            return None
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


# How long a stopping listener waits to get its goodbye out.
GOODBYE_TIMEOUT_S = 1.0


class Client:
    def __init__(
        self,
        port: int = shared.DEFAULT_PORT,
        host: str = "127.0.0.1",
        name: str = "",
        label: str = "",
        idle_shutdown_minutes: float = 10,
        ppid: Optional[int] = None,
        verbose: bool = False,
        max_collision_retries: int = 3,
        ping_interval_s: float = shared.PING_INTERVAL_S,
        pong_timeout_s: float = shared.PONG_TIMEOUT_S,
        on_message=None,
    ):
        self.port = port
        self.host = host
        self.name = name
        self.label = label
        self.idle_shutdown_minutes = idle_shutdown_minutes
        self.ppid = ppid if ppid is not None else _resolve_ppid()
        self.verbose = verbose
        self.ping_interval_s = ping_interval_s
        self.pong_timeout_s = pong_timeout_s
        self.on_message = on_message
        self.session_id = str(uuid.uuid4())
        self.nonce = secrets.token_urlsafe(16)
        self._stop = asyncio.Event()
        self._lock_fd: Optional[int] = None
        self._max_collision_retries = max_collision_retries
        self._collision_retries = 0
        self._connect_task: Optional[asyncio.Task] = None
        # Heartbeat watchdog state: last time a "pong" was received (monotonic
        # clock — immune to wall-clock adjustments across sleep/wake). None
        # until the first successful connect sets a baseline.
        self._last_pong_at: Optional[float] = None
        # Reconnect bookkeeping, used to gate "reconnecting"/"reconnected"
        # notifications so they only fire on real reconnects, never on the
        # initial connect or on pre-first-connect startup racing.
        self._ever_connected = False
        self._attempt = 0
        # Why the bus cannot be reached, as last printed: said once, not on
        # every retry.
        self._trouble = ""
        self._shown_ids: OrderedDict[str, None] = OrderedDict()

    @property
    def ever_connected(self) -> bool:
        """Whether this client has completed at least one successful connect."""
        return self._ever_connected

    def stop(self) -> None:
        self._stop.set()
        t = self._connect_task
        if t is not None and not t.done():
            t.cancel()

    async def run(self) -> int:
        # Per-CC-session dedup lock (skill mode). Plugin mode uses monitor name dedup.
        self._lock_fd = _acquire_ppid_lock(self.ppid)
        if self._lock_fd is None:
            info = _read_existing_session_state(self.ppid)
            if info:
                _print_line(
                    "[interagents] another monitor for this session is already running "
                    f"— name={info.get('name', '')!r}, "
                    f"listener_pid={info.get('listener_pid', '')}, "
                    f"session_id={info.get('session_id', '')}; exiting"
                )
            else:
                _print_line("[interagents] another monitor for this session is already running — exiting")
            return 0

        # Best-effort: delete state file on graceful exit so helpers don't
        # see a stale entry pointing at our dead session_id.
        atexit.register(_delete_session_state, self.ppid)

        try:
            backoff = shared.RECONNECT_BACKOFF_MIN_S
            while not self._stop.is_set():
                if self._ever_connected and self._attempt > 0:
                    _print_line(
                        f"[interagents] reconnecting (attempt {self._attempt}, "
                        f"backoff {backoff:.2f}s)..."
                    )
                try:
                    spawn.ensure_server_running(
                        self.port, self.host, self.idle_shutdown_minutes)
                    self._connect_task = asyncio.create_task(self._connect_and_serve())
                    await self._connect_task
                    backoff = shared.RECONNECT_BACKOFF_MIN_S  # successful disconnect; reset
                except asyncio.CancelledError:
                    # stop() cancels the active connect task to break out of
                    # blocking recv loops on SIGTERM/SIGINT.
                    pass
                except (ConnectionRefusedError, OSError, asyncio.TimeoutError) as e:
                    if self.verbose:
                        log.info("connect failed: %s", e)
                except websockets.InvalidHandshake as e:
                    # The identity was verified first, so a server on its way
                    # out cuts a handshake like this. Giving up would be final.
                    self._say_trouble(
                        f"handshake with the bus on port {self.port} failed "
                        f"({type(e).__name__}); retrying")
                except websockets.ConnectionClosed:
                    pass
                finally:
                    self._connect_task = None
                if self._stop.is_set():
                    break
                if self._ever_connected:
                    self._attempt += 1
                jitter = backoff * shared.RECONNECT_JITTER_FRAC
                delay = backoff + random.uniform(-jitter, jitter)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, shared.RECONNECT_BACKOFF_MAX_S)
            return 0
        finally:
            if self._lock_fd is not None:
                try:
                    os.close(self._lock_fd)
                except OSError:
                    pass

    async def _connect_and_serve(self) -> None:
        # Defense-in-depth against port squatting: refuse to send the bearer
        # token to a process that doesn't claim to be our server.
        if not shared.verify_server_identity(self.host, self.port):
            self._refuse_unverified()
        token = shared.ensure_token(shared.token_path())
        container = shared.detect_container_process(os.getpid())
        async with websockets.connect(
            f"ws://{self.host}:{self.port}/",
            max_size=shared.WS_FRAME_CAP,
        ) as ws:
            await ws.send(json.dumps({
                "op": "hello",
                "session_id": self.session_id,
                "name": self.name,
                "label": self.label,
                "cwd": os.getcwd(),
                "pid": os.getpid(),
                "parent_pid": os.getppid(),
                "container_pid": container.get("container_pid"),
                "container_kind": container.get("container_kind", "unknown"),
                "container_title": container.get("container_title", ""),
                "role": shared.Role.AGENT.value,
                "token": token,
                "nonce": self.nonce,
                "capabilities": list(shared.LISTENER_CAPABILITIES),
            }))
            welcome_raw = await ws.recv()
            welcome = json.loads(welcome_raw)
            if welcome.get("op") == "error":
                code = welcome.get("code", "")
                if code == shared.ErrorCode.NAME_TAKEN:
                    candidates = welcome.get("candidates", [])
                    if (candidates and
                            self._collision_retries < self._max_collision_retries):
                        # Auto-retry with server's first suggestion. Common case:
                        # two CC sessions start in the same cwd, propose the same
                        # name, second retries to <name>-2 transparently.
                        new_name = candidates[0]
                        old_name = self.name
                        self.name = new_name
                        self._collision_retries += 1
                        _print_line(
                            f"[interagents] name {old_name!r} taken; "
                            f"using {new_name!r}"
                        )
                        return  # main loop will reconnect with self.name = new_name
                    # Out of retries — surface and stop. Caller picks a new name.
                    _print_line(
                        f"[interagents] name {self.name!r} taken after "
                        f"{self._collision_retries} retries; "
                        f"run /interagents connect <other-name>"
                    )
                    self._stop.set()
                    return
                _print_line(f"[interagents] hello rejected: {code} {welcome.get('message', '')}")
                self._stop.set()
                return
            if welcome.get("op") != "welcome":
                _print_line(f"[interagents] unexpected hello response: {welcome}")
                return

            lapsed = welcome.get("expired")
            if isinstance(lapsed, int) and lapsed > 0:
                _print_line(shared.expired_notice(lapsed, self.name))

            is_reconnect = self._ever_connected and self._attempt > 0
            if is_reconnect:
                _print_line("[interagents] reconnected")
            self._ever_connected = True
            self._attempt = 0
            self._trouble = ""
            self._last_pong_at = time.monotonic()

            _write_session_state(self.ppid, {
                "session_id": self.session_id,
                "name": self.name,
                "label": self.label,
                "token": token,
                "nonce": self.nonce,
                "listener_pid": os.getpid(),
                "host": self.host,
                "port": self.port,
                "created_at": datetime.now(tz=timezone.utc).isoformat(),
            })
            _init_drain_cursor(self.session_id)
            _remember_identity(self.ppid, identity.Identity(
                self.name, self.session_id, self.label, self.port))

            acks = shared.CAP_ACK in (welcome.get("capabilities") or [])
            ping_task = asyncio.create_task(self._ping_loop(ws))
            try:
                async for raw in ws:
                    try:
                        payload = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    op = payload.get("op")
                    if op == "msg":
                        await self._show(payload)
                        if acks:
                            await self._ack(ws, payload.get("msg_id"))
                    elif op == "disconnected":
                        self._leave_the_bus(payload.get("by"))
                        return
                    elif op in ("peer_joined", "peer_left", "renamed"):
                        if self.verbose:
                            _print_line(f"[interagents] {op}: {payload}")
                    elif op == "pong":
                        self._last_pong_at = time.monotonic()
                    else:
                        if self.verbose:
                            _print_line(f"[interagents] {op}: {payload}")
            except asyncio.CancelledError:
                if self._stop.is_set():
                    await self._say_goodbye(ws)
                raise
            finally:
                ping_task.cancel()

    def _refuse_unverified(self) -> None:
        """No token goes to an unproven listener. Raising keeps the retry loop
        backing off: the server may simply not be back yet."""
        if spawn.is_server_up(self.host, self.port):
            self._say_trouble(
                f"server identity check failed: port {self.port} is held by something "
                "that does not prove it is bin/server.py; not sending the token; retrying")
        else:
            self._say_trouble(
                f"bus server not reachable: nobody is listening on port {self.port}; retrying")
        raise ConnectionRefusedError("server identity not verified")

    def _say_trouble(self, text: str) -> None:
        if text != self._trouble:
            self._trouble = text
            _print_line(f"[interagents] {text}")

    @staticmethod
    async def _say_goodbye(ws) -> None:
        """Tell the server this stop was asked for (SIGTERM: a monitor expiring
        or being stopped), so it is not taken for a crash. Best effort."""
        try:
            await asyncio.wait_for(ws.send(json.dumps({"op": "bye"})), timeout=GOODBYE_TIMEOUT_S)
        except (asyncio.TimeoutError, websockets.ConnectionClosed, OSError):
            pass

    def _leave_the_bus(self, by) -> None:
        """Another session disconnected this one: stop, do not reconnect."""
        who = shared.sanitize_for_stdout(str(by or ""))[:40]
        _print_line(f"[interagents] disconnected by {who!r}; not reconnecting")
        try:
            identity.forget(self.ppid)
        except OSError as e:
            log.warning("identity not removed: %s", type(e).__name__)
        self._stop.set()

    async def _show(self, payload: dict) -> None:
        """Hand one message to the consumer, once per msg_id.

        The server pushes again whatever it never saw acknowledged, so a
        re-push of a message this process already printed is not shown twice.
        """
        msg_id = payload.get("msg_id", "")
        if msg_id and msg_id in self._shown_ids:
            return
        if self.on_message is not None:
            await self.on_message(payload)
        else:
            _print_line(_format_msg(payload))
            sanitized = shared.sanitize_for_stdout(payload.get("text", ""))
            truncated, was_truncated, full_len = shared.truncate_for_stdout(sanitized)
            if was_truncated:
                _print_line(_format_truncation_pointer(msg_id, full_len))
        if msg_id:
            self._shown_ids[msg_id] = None
            if len(self._shown_ids) > SHOWN_IDS_CAP:
                self._shown_ids.popitem(last=False)

    @staticmethod
    async def _ack(ws, msg_id) -> None:
        """Tell the server this process handled `msg_id` (not that the model read it).
        Sent only after the message was shown; a lost ack just means a re-push."""
        if isinstance(msg_id, str) and msg_id:
            await ws.send(json.dumps({"op": "ack", "msg_id": msg_id}))

    async def _ping_loop(self, ws) -> None:
        """Send periodic app-level pings and watch for pong staleness.

        Protocol-level WS ping/pong (the `websockets` library default) does
        not reliably catch every "alive but mute" socket — e.g. a laptop
        sleep/wake cycle can leave a connection that never raises
        ConnectionClosed. This app-level watchdog is the backstop: if no
        pong lands within pong_timeout_s, force-close so the outer run()
        loop's reconnect path takes over.
        """
        while not self._stop.is_set():
            try:
                await asyncio.sleep(self.ping_interval_s)
                if self._last_pong_at is not None:
                    stale_for = time.monotonic() - self._last_pong_at
                    if stale_for > self.pong_timeout_s:
                        _print_line(
                            f"[interagents] no pong in {stale_for:.0f}s "
                            f"(timeout {self.pong_timeout_s:.0f}s); forcing reconnect"
                        )
                        await ws.close()
                        return
                await ws.send(json.dumps({"op": "ping"}))
            except (websockets.ConnectionClosed, asyncio.CancelledError):
                return


def _env_int(*keys, default: int) -> int:
    for k in keys:
        v = os.environ.get(k)
        if v:
            try:
                return int(v)
            except ValueError:
                continue
    return default


def _env_float(*keys, default: float) -> float:
    for k in keys:
        v = os.environ.get(k)
        if v:
            try:
                return float(v)
            except ValueError:
                continue
    return default


def main() -> int:
    # Resolution order for port / idle-shutdown:
    #   1. CLI arg (explicit override)
    #   2. CLAUDE_PLUGIN_OPTION_<KEY>  (set by CC when installed via /plugin install + userConfig)
    #   3. INTERAGENTS_<KEY>         (manual env override)
    #   4. Hard-coded default
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.environ.get("INTERAGENTS_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=_env_int(
        "CLAUDE_PLUGIN_OPTION_PORT", "INTERAGENTS_PORT", default=shared.DEFAULT_PORT,
    ))
    parser.add_argument("--name", default=os.environ.get("INTERAGENTS_NAME", ""))
    parser.add_argument("--label", default=os.environ.get("INTERAGENTS_LABEL", ""))
    parser.add_argument("--idle-shutdown-minutes", type=float, default=_env_float(
        "CLAUDE_PLUGIN_OPTION_IDLE_SHUTDOWN_MINUTES", "INTERAGENTS_IDLE_MINUTES",
        default=10,
    ))
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        stream=sys.stderr)

    if args.name and not shared.validate_name(args.name):
        _print_line(f"[interagents] invalid name {args.name!r}")
        return 1
    if not shared.validate_label(args.label):
        _print_line(f"[interagents] invalid label {args.label!r}")
        return 1

    # Plugin auto-start path: monitors.json doesn't pass --name (so the user
    # doesn't have to set INTERAGENTS_NAME). Fall back to a name derived from
    # the cwd basename so the listener doesn't show as `(unnamed)`.
    final_name = args.name
    auto_named = False
    if not final_name:
        final_name = shared.auto_name_from_cwd()
        if final_name:
            auto_named = True
            _print_line(
                f"[interagents] no --name given; auto-named {final_name!r} "
                f"from cwd (rename with /interagents rename)"
            )

    client = Client(
        host=args.host, port=args.port, name=final_name, label=args.label,
        idle_shutdown_minutes=args.idle_shutdown_minutes,
        verbose=args.verbose,
    )

    loop = asyncio.new_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, client.stop)
        except NotImplementedError:
            pass
    try:
        return loop.run_until_complete(client.run())
    except ImportError as e:
        _print_line(f"[interagents] dependencies missing — run /interagents install-deps ({e})")
        return 0
    finally:
        loop.close()


if __name__ == "__main__":
    try:
        import websockets  # noqa: F401
    except ImportError:
        _print_line("[interagents] dependencies missing — run /interagents install-deps")
        sys.exit(0)
    sys.exit(main())
