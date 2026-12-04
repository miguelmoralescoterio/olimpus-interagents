"""WebSocket server for the interagents bus."""

from __future__ import annotations

# Bootstrap: re-exec under the project's isolated venv if it exists.
# (Server is normally spawned by client.py with sys.executable already
# pointing at the venv; this guards against direct `python3 server.py`
# invocations.)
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
import logging
import signal
import socket
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Optional

import websockets
from websockets.server import WebSocketServerProtocol

# Allow running as a script: ensure the skill dir is on sys.path so
# `from bin import shared` finds the package at <skill-dir>/bin/.
_SKILL_DIR = Path(__file__).resolve().parent.parent
if str(_SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(_SKILL_DIR))

from bin import (
    bootstrap, clientsweep, eventschema, identity, policy, presence, retention, shared,
)
from bin.ports import (
    PurgeReport,
    LifecycleEvent, LifecycleObserver, MessageStore, RetentionConfigError, StoreConfigError,
)

log = logging.getLogger("interagents.server")

# How far back mail that never arrived still counts, and how long a connected
# listener may take to confirm a push.
DEAF_WINDOW = timedelta(days=7)
UNCONFIRMED_AFTER = timedelta(seconds=120)

LIVE_MONITOR_STRATEGY = "live_monitor"
# Lookback for re-attaching unread directs on reconnect. Bounded so a re-armed
# monitor does not drag the whole unread history into every new session.
DEFAULT_DIRECT_CATCHUP_SECONDS = 24 * 3600
# A pulse is a "still there?" ping sent every couple of hours; one nobody
# received within this window is stale and is closed (with a trace), not queued.
DEFAULT_PULSE_TTL_SECONDS = 3600
# A name still held by a connection that no longer answers (a zombie) blocks
# the live client that wants it. Before refusing a name, the holder gets this
# long to answer a ping; 0 turns the check off (the old behaviour).
DEFAULT_ZOMBIE_PROBE_SECONDS = 3.0
DEFAULT_EXPIRY_SWEEP_SECONDS = 300
# Every connected agent is pinged this often; one that does not answer in time is
# a socket with nobody behind it and leaves the roster. 0 turns the sweep off.
DEFAULT_LIVENESS_SWEEP_SECONDS = 30.0
DEFAULT_LIVENESS_TIMEOUT_SECONDS = 10.0
# While this young, and while an agent that dropped is this recently gone, a
# listing is declared partial.
DEFAULT_LIST_WARMUP_SECONDS = 30.0
DEFAULT_MISSING_WINDOW_SECONDS = 300.0
# A listener that said goodbye has this long to be re-armed before it is missed.
DEFAULT_REARM_GRACE_SECONDS = 120.0
# A connected agent with this many directs waiting this long, and not one message
# sent since, is marked: alive, but nobody seems to be reading. 0 turns it off.
DEFAULT_UNREAD_COUNT = 5
DEFAULT_UNREAD_MINUTES = 30.0
# How long a peer being disconnected has to take the notice before it is closed.
DISCONNECT_NOTICE_TIMEOUT_S = 2.0


@dataclass
class ClientState:
    session_id: str
    role: shared.Role
    name: str
    label: str
    cwd: str
    pid: int
    nonce: str
    ws: WebSocketServerProtocol
    parent_pid: int = 0
    container_pid: int = 0
    container_kind: str = "unknown"
    container_title: str = ""
    capabilities: frozenset = frozenset()
    since: datetime = field(default_factory=lambda: datetime.now(tz=timezone.utc))
    left_reason: str = presence.DROPPED


# Time given to the bus between two slices of a purge.
PURGE_SLICE_PAUSE_SECONDS = 0.05
CLIENTS_SWEEP_ENV = "INTERAGENTS_CLIENTS_SWEEP"


class Server:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = shared.DEFAULT_PORT,
        idle_shutdown_minutes: float = 10,
        sock: Optional[socket.socket] = None,
        observers: Optional[tuple[LifecycleObserver, ...]] = None,
    ):
        self.host = host
        self.port = port
        self.idle_shutdown_seconds = max(0, idle_shutdown_minutes * 60)
        self._sock = sock
        self._token: Optional[str] = None
        self._registry: dict[str, ClientState] = {}
        self._registry_lock = asyncio.Lock()
        # Rate-limit windows keyed by the *listener* session_id so helpers
        # (control role) can't bypass by opening fresh connections per send.
        self._broadcast_windows: dict[str, deque] = {}
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._last_activity = time.monotonic()
        self._store: Optional[MessageStore] = None
        self._broadcast_catchup_seconds = self._env_float(
            "INTERAGENTS_BROADCAST_CATCHUP_SECONDS",
            default=0,
        )
        self._direct_catchup_seconds = self._env_float(
            "INTERAGENTS_DIRECT_CATCHUP_SECONDS",
            default=DEFAULT_DIRECT_CATCHUP_SECONDS,
        )
        self._pulse_ttl_seconds = self._env_float(
            "INTERAGENTS_PULSE_TTL_SECONDS",
            default=DEFAULT_PULSE_TTL_SECONDS,
        )
        self._expiry_sweep_seconds = self._env_float(
            "INTERAGENTS_EXPIRY_SWEEP_SECONDS",
            default=DEFAULT_EXPIRY_SWEEP_SECONDS,
        )
        self._zombie_probe_seconds = self._env_float(
            "INTERAGENTS_ZOMBIE_PROBE_SECONDS",
            default=DEFAULT_ZOMBIE_PROBE_SECONDS,
        )
        self._liveness_sweep_seconds = self._env_float(
            "INTERAGENTS_LIVENESS_SWEEP_SECONDS",
            default=DEFAULT_LIVENESS_SWEEP_SECONDS,
        )
        self._liveness_timeout_seconds = self._env_float(
            "INTERAGENTS_LIVENESS_TIMEOUT_SECONDS",
            default=DEFAULT_LIVENESS_TIMEOUT_SECONDS,
        )
        self._unread_count = int(self._env_float(
            "INTERAGENTS_UNREAD_COUNT", default=DEFAULT_UNREAD_COUNT,
        ))
        self._unread_seconds = 60 * self._env_float(
            "INTERAGENTS_UNREAD_MINUTES", default=DEFAULT_UNREAD_MINUTES,
        )
        # None: the event recorder, which only exists once `serve` has a store.
        self._injected_observers = observers
        self._observers = observers or ()
        self._events = None
        self._inbox_backfilled = False
        self._roster = presence.Roster(
            started=time.time(),
            warmup_seconds=self._env_float(
                "INTERAGENTS_LIST_WARMUP_SECONDS", default=DEFAULT_LIST_WARMUP_SECONDS,
            ),
            window_seconds=self._env_float(
                "INTERAGENTS_MISSING_WINDOW_SECONDS", default=DEFAULT_MISSING_WINDOW_SECONDS,
            ),
            grace_seconds=self._env_float(
                "INTERAGENTS_REARM_GRACE_SECONDS", default=DEFAULT_REARM_GRACE_SECONDS,
            ),
        )
        self._warn_about_the_roster()
        if os.environ.get("INTERAGENTS_RETENTION_DAYS") is not None:
            log.warning("INTERAGENTS_RETENTION_DAYS is no longer read; set "
                        "'retention_days' in the settings table")

    def _warn_about_the_roster(self) -> None:
        """Settings that would make `list` quieter than it looks must be heard."""
        if self._roster.window_seconds <= 0:
            log.warning("INTERAGENTS_MISSING_WINDOW_SECONDS is 0: no agent is ever "
                        "reported missing")
        elif self._roster.grace_clamped:
            log.warning("INTERAGENTS_REARM_GRACE_SECONDS does not fit inside the "
                        "%.0fs missing window; using %.0fs",
                        self._roster.window_seconds, self._roster.grace_seconds)

    async def serve(self) -> None:
        shared.secure_dir(shared.data_dir())
        self._token = shared.ensure_token(shared.token_path())
        try:
            self._store = bootstrap.open_store()
            startup_ts = datetime.now(tz=timezone.utc).isoformat()
            self._store.mark_stale_sessions(
                checked_at=startup_ts,
                grace_seconds=shared.PONG_TIMEOUT_S,
            )
        except StoreConfigError as e:
            log.error("message store misconfigured, refusing to start: %s", e)
            raise
        except Exception as e:
            log.warning("sqlite persistence disabled: %s", e)
            self._store = None

        self._open_event_log()
        self._restore_roster()
        self._backfill_inbox()
        self._log_past_ttl()

        listen_sock = self._sock
        if listen_sock is None:
            # Direct-bind path: bind ourselves while the socket is NOT yet
            # listening. This keeps the "publish identity before TCP probes can
            # succeed" invariant without trusting a pidfile for a process that
            # may fail to bind because the port is already taken.
            listen_sock = self._bind_socket()

        # Whether the socket came from spawn.py's --fd election or from the
        # direct-bind path above, it is bound but NOT yet listening. Write
        # identity FIRST, then call listen(), so wait_for_server's TCP probe
        # never succeeds before the pidfile exists. Closes the race where a
        # client would refuse to connect ("server identity check failed")
        # because the kernel started accepting connections before identity
        # publish.
        try:
            shared.write_server_identity(os.getpid(), self.host, self.port)
            listen_sock.listen(socket.SOMAXCONN)
            listen_sock.setblocking(False)

            kwargs = dict(max_size=shared.WS_FRAME_CAP, max_queue=1, ping_interval=None)
            server = await websockets.serve(self._handler, sock=listen_sock, **kwargs)
        except Exception:
            listen_sock.close()
            self._unlink_own_identity()
            raise

        self._ready.set()
        log.info("interagents server listening on %s", self.port)
        self._record("server_started")
        self._rescues = bootstrap.open_rescue_recorder()
        self._rescues.server_started()

        self._expire_undelivered()
        self._roster.started = time.time()
        idle_task = asyncio.create_task(self._idle_shutdown_loop())
        sweep_task = asyncio.create_task(self._expiry_sweep_loop())
        liveness_task = asyncio.create_task(self._liveness_sweep_loop())
        purge_task = asyncio.create_task(self._purge_loop())
        try:
            await self._stop.wait()
        finally:
            idle_task.cancel()
            sweep_task.cancel()
            liveness_task.cancel()
            purge_task.cancel()
            server.close()
            await server.wait_closed()
            self._record("server_stopped")
            self._rescues.note("server_stopped")
            if self._store is not None:
                self._store.close()
            # Only remove the pidfile/meta if they still belong to this server
            # — avoids race where a fresh server has already taken over the
            # endpoint and rewritten identity before we exit cleanup.
            self._unlink_own_identity()

    def _unlink_own_identity(self) -> None:
        for p in (
            shared.pidfile_path(self.port, self.host),
            shared.pidfile_meta_path(self.port, self.host),
        ):
            try:
                if p.name.endswith(".pid"):
                    try:
                        current_pid = int(p.read_text().strip())
                    except (OSError, ValueError):
                        continue
                    if current_pid != os.getpid():
                        continue
                else:
                    try:
                        meta = json.loads(p.read_text())
                        if not isinstance(meta, dict) or meta.get("pid") != os.getpid():
                            continue
                    except (OSError, json.JSONDecodeError):
                        continue
                p.unlink()
            except OSError:
                pass

    def _bind_socket(self) -> socket.socket:
        infos = socket.getaddrinfo(
            self.host,
            self.port,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
        last_error: Optional[OSError] = None
        for family, socktype, proto, _canonname, sockaddr in infos:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(sockaddr)
                return sock
            except OSError as e:
                last_error = e
                sock.close()
        if last_error is not None:
            raise last_error
        raise OSError(f"could not resolve bind address {self.host!r}:{self.port}")

    async def wait_ready(self) -> None:
        await self._ready.wait()

    def stop(self) -> None:
        self._stop.set()

    async def _idle_shutdown_loop(self) -> None:
        if self.idle_shutdown_seconds <= 0:
            return
        while not self._stop.is_set():
            try:
                await asyncio.sleep(min(5, self.idle_shutdown_seconds))
            except asyncio.CancelledError:
                return
            now = time.monotonic()
            async with self._registry_lock:
                if not self._registry and (now - self._last_activity) >= self.idle_shutdown_seconds:
                    log.info("idle shutdown")
                    self._stop.set()
                    return

    async def _expiry_sweep_loop(self) -> None:
        """Close expired undelivered pulses even if their agent never returns."""
        if self._expiry_sweep_seconds <= 0:
            return
        while not self._stop.is_set():
            try:
                await asyncio.sleep(self._expiry_sweep_seconds)
            except asyncio.CancelledError:
                return
            self._expire_undelivered()

    async def _purge_loop(self) -> None:
        """Remove old history one batch at a time. It waits before the first
        batch, so the bus is already serving, and never runs two at once."""
        try:
            while self._store is not None and not self._stop.is_set():
                await asyncio.sleep(self._purge_pause_seconds())
                await self._purge_once()
                self._purge_events_once()
                self._sweep_clients_once()
        except asyncio.CancelledError:
            return

    def _sweep_clients_once(self) -> None:
        """Deleting files on the user's machine is opt-in: off unless set to 1."""
        if os.environ.get(CLIENTS_SWEEP_ENV) != "1":
            return
        try:
            report = clientsweep.sweep_and_record(self._store)
        except Exception as e:
            log.warning("clients sweep failed, will retry: %s", type(e).__name__)
            return
        log.info("clients sweep: %s", report.detail())

    def _purge_pause_seconds(self) -> float:
        try:
            return retention.next_pause_seconds(self._store)
        except Exception as e:
            log.warning("purge settings unreadable: %s", type(e).__name__)
            return retention.DEFAULT_PAUSE_SECONDS

    async def _purge_once(self) -> None:
        parts = []
        outcome = eventschema.PURGE_OK
        try:
            for part in retention.sweep_slices(self._store):
                parts.append(part)
                await asyncio.sleep(PURGE_SLICE_PAUSE_SECONDS)
        except RetentionConfigError as e:
            outcome = eventschema.PURGE_SKIPPED
            log.warning("purge skipped: %s", e)
        except asyncio.CancelledError:
            self._record_history_purge(parts, eventschema.PURGE_INTERRUPTED)
            raise
        except Exception as e:
            outcome = eventschema.PURGE_FAILED
            log.warning("purge failed, will retry: %s", type(e).__name__)
        self._record_history_purge(parts, outcome)
        # Slices already committed are reported even if a later one failed.
        if parts:
            self._log_purge(retention.merge(parts))

    def _record_history_purge(self, parts: list, outcome: str) -> None:
        """One row per cycle. Its counts are what was confirmed before it ended."""
        report = retention.merge(parts) if parts else PurgeReport()
        # No boundary came back from a sweep that finished: retention is off.
        if outcome == eventschema.PURGE_OK and not report.cutoff:
            outcome = eventschema.PURGE_DISABLED
        counts = dict(report.tables)
        self._record(
            "history_purge", code=outcome, count=report.deleted, cutoff=report.cutoff,
            detail=eventschema.table_counts(eventschema.HISTORY_TABLES, counts)
            if report.cutoff else "",
        )

    @staticmethod
    def _log_purge(report) -> None:
        if report.deleted or report.remaining:
            log.info(
                "purge: deleted=%d older_than=%dd purged_undelivered=%d "
                "purged_unread=%d remaining=%d%s took=%dms",
                report.deleted, report.older_than_days, report.purged_undelivered,
                report.purged_unread, report.remaining,
                "+" if report.remaining_capped else "", report.took_ms,
            )

    def _purge_events_once(self) -> None:
        try:
            cutoff = retention.events_cutoff(self._store)
            deleted = retention.sweep_events(self._store)
        except RetentionConfigError as e:
            log.warning("event purge skipped: %s", e)
            self._record("event_purge", code=eventschema.PURGE_SKIPPED)
            return
        except Exception as e:
            log.warning("event purge failed, will retry: %s", type(e).__name__)
            self._record("event_purge", code=eventschema.PURGE_FAILED)
            return
        self._record(
            "event_purge", count=deleted, cutoff=cutoff,
            code=eventschema.PURGE_OK if cutoff else eventschema.PURGE_DISABLED,
            detail=f"events={deleted}" if cutoff else "",
        )
        if deleted:
            log.info("purge: deleted_events=%d", deleted)

    def _open_event_log(self) -> None:
        self._events = bootstrap.open_event_recorder(self._store)
        if self._injected_observers is None:
            self._observers = bootstrap.lifecycle_observers(self._events)

    def _record(self, kind: str, **fields) -> None:
        if self._events is not None:
            self._events.record(kind, **fields)

    def _lapsed_to_tell(self, state: ClientState, now: str) -> int:
        """Only a listener that can say it: telling one that cannot would burn
        the single notice."""
        if (self._store is None or not state.name or state.role != shared.Role.AGENT
                or shared.CAP_EXPIRED_NOTICE not in state.capabilities):
            return 0
        self._backfill_inbox()
        try:
            return self._store.expired_unnotified(name=state.name, now=now)
        except Exception as e:
            log.warning("sqlite expired count failed: %s", type(e).__name__)
            return 0

    def _mark_told(self, name: str, now: str) -> None:
        try:
            self._store.mark_expired_notified(name=name, now=now)
        except Exception as e:
            log.warning("sqlite expired notice not marked, will repeat: %s", type(e).__name__)

    def _log_past_ttl(self) -> None:
        """What the age limit is holding back, said once per start."""
        if self._store is None:
            return
        try:
            count = self._store.past_ttl_owed(now=datetime.now(tz=timezone.utc).isoformat())
        except Exception as e:
            log.warning("sqlite expired count failed: %s", type(e).__name__)
            return
        if count:
            log.info("%d undelivered direct(s) are past the %s limit and will not be "
                     "delivered; %s=0 brings them back",
                     count, shared.direct_ttl_hours(), shared.DIRECT_TTL_ENV)

    def _expire_undelivered(self, name: Optional[str] = None) -> None:
        if self._store is None:
            return
        try:
            closed = self._store.expire_undelivered(
                now=datetime.now(tz=timezone.utc).isoformat(), name=name,
            )
        except Exception as e:
            log.warning("sqlite expiry sweep failed: %s", e)
            return
        if closed:
            self._record("pulses_expired", count=len(closed))
            log.info("expired %d undelivered message(s): %s", len(closed), ",".join(closed))

    def _restore_roster(self) -> None:
        """Whoever was connected to the previous server and has not come back is
        missing from this one."""
        if self._store is None:
            return
        now = datetime.now(tz=timezone.utc)
        try:
            self._store.close_orphaned_agents(
                at=now.isoformat(), reason=presence.SERVER_RESTART,
            )
            since = now - timedelta(seconds=self._roster.window_seconds)
            for row in self._store.departed_agents(since=since.isoformat()):
                self._roster.left(
                    row["name"], row["left_reason"],
                    datetime.fromisoformat(row["left_at"]).timestamp(),
                )
        except Exception as e:
            log.warning("sqlite roster restore failed: %s", e)

    def _agent_joined(self, state: ClientState) -> None:
        if state.role != shared.Role.AGENT or not state.name:
            return
        at = datetime.now(tz=timezone.utc).isoformat()
        self._roster.joined(state.name)
        known = False
        if self._store is not None:
            try:
                known = self._store.agent_joined(
                    name=state.name, label=state.label, session_id=state.session_id, at=at,
                )
            except Exception as e:
                log.warning("sqlite agent persistence failed: %s", e)
        self._emit(LifecycleEvent(
            "reconnected" if known else "connected", state.name, state.session_id, at,
        ))

    def _agent_left(self, state: ClientState, reason: str) -> None:
        if state.role != shared.Role.AGENT or not state.name:
            return
        at = datetime.now(tz=timezone.utc).isoformat()
        self._roster.left(state.name, reason, time.time())
        if self._store is not None:
            try:
                self._store.agent_left(
                    name=state.name, session_id=state.session_id, at=at, reason=reason,
                )
            except Exception as e:
                log.warning("sqlite agent persistence failed: %s", e)
        self._emit(LifecycleEvent("left", state.name, state.session_id, at, reason))

    def _emit(self, event: LifecycleEvent) -> None:
        for observer in self._observers:
            try:
                observer.on_lifecycle(event)
            except Exception as e:
                log.warning("lifecycle observer failed on %s: %s", event.kind, e)

    def _agent_spoke(self, msg: dict) -> None:
        if self._store is None or not msg["from_name"]:
            return
        try:
            self._store.agent_spoke(name=msg["from_name"], at=msg["ts"])
        except Exception as e:
            log.warning("sqlite agent persistence failed: %s", e)

    async def _liveness_sweep_loop(self) -> None:
        if self._liveness_sweep_seconds <= 0:
            return
        while not self._stop.is_set():
            try:
                await asyncio.sleep(self._liveness_sweep_seconds)
            except asyncio.CancelledError:
                return
            await self._sweep_unresponsive()

    async def _sweep_unresponsive(self) -> None:
        """Drop the agents whose connection no longer answers.

        This only proves that nobody is behind the socket. A live process that
        nobody reads answers the ping and stays: evicting it would lose it
        messages, so `list` marks it instead.
        """
        async with self._registry_lock:
            agents = [c for c in self._registry.values() if c.role == shared.Role.AGENT]
        silent = await asyncio.gather(
            *(self._is_zombie(c, self._liveness_timeout_seconds) for c in agents)
        )
        for agent, dead in zip(agents, silent):
            if dead:
                await self._evict(agent, "unresponsive")

    async def _handler(self, ws: WebSocketServerProtocol) -> None:
        state: Optional[ClientState] = None
        try:
            try:
                first = await asyncio.wait_for(ws.recv(), timeout=10.0)
            except asyncio.TimeoutError:
                return
            try:
                payload = json.loads(first)
            except json.JSONDecodeError:
                await self._send_error(ws, shared.ErrorCode.UNKNOWN_OP, "malformed JSON")
                return
            if not isinstance(payload, dict):
                await self._send_error(ws, shared.ErrorCode.INVALID_PAYLOAD,
                                       "frame must be a JSON object")
                return
            if payload.get("op") != "hello":
                await self._send_error(ws, shared.ErrorCode.UNKNOWN_OP, "first frame must be hello")
                return
            state = await self._handle_hello(ws, payload)
            if state is None:
                return
            await self._dispatch_loop(state)
        except websockets.ConnectionClosed:
            pass
        except Exception as e:
            log.exception("handler error: %s", e)
        finally:
            if state is not None:
                await self._unregister(state)

    async def _handle_hello(self, ws, payload) -> Optional[ClientState]:
        if payload.get("token") != self._token:
            await self._send_error(ws, shared.ErrorCode.UNAUTHORIZED, "bad token")
            return None
        # Type-check fields before passing to validators / int(...). Hostile or
        # buggy peers might send `name=null`, `pid="x"`, `label=123`, etc.
        name = payload.get("name", "")
        label = payload.get("label", "")
        if not isinstance(name, str) or not isinstance(label, str):
            await self._send_error(ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "name and label must be strings")
            return None
        if name and not shared.validate_name(name):
            await self._send_error(ws, shared.ErrorCode.INVALID_NAME, "invalid name")
            return None
        if not shared.validate_label(label):
            await self._send_error(ws, shared.ErrorCode.INVALID_LABEL, "invalid label")
            return None
        try:
            role = shared.Role(payload.get("role", "agent"))
        except (ValueError, TypeError):
            await self._send_error(ws, shared.ErrorCode.INVALID_PAYLOAD, "bad role")
            return None
        # Coerce pid; accept missing/invalid as 0.
        try:
            pid_int = int(payload.get("pid", 0))
        except (TypeError, ValueError):
            pid_int = 0
        try:
            parent_pid_int = int(payload.get("parent_pid", 0))
        except (TypeError, ValueError):
            parent_pid_int = 0
        try:
            container_pid_int = int(payload.get("container_pid", 0) or 0)
        except (TypeError, ValueError):
            container_pid_int = 0
        container_kind = payload.get("container_kind", "unknown")
        if not isinstance(container_kind, str):
            container_kind = "unknown"
        container_title = payload.get("container_title", "")
        if not isinstance(container_title, str):
            container_title = ""
        capabilities = self._negotiate_capabilities(payload.get("capabilities"))
        # Session_id and nonce must be strings if provided.
        sid_raw = payload.get("session_id")
        if sid_raw is not None and not isinstance(sid_raw, str):
            await self._send_error(ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "session_id must be a string")
            return None
        nonce_raw = payload.get("nonce", "")
        if not isinstance(nonce_raw, str):
            await self._send_error(ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "nonce must be a string")
            return None

        # Control role: act on behalf of an existing agent. Validate `for_session`
        # plus its `nonce` against the registered listener.
        if role == shared.Role.CONTROL:
            for_session = payload.get("for_session", "")
            if not isinstance(for_session, str):
                await self._send_error(ws, shared.ErrorCode.INVALID_PAYLOAD,
                                       "for_session must be a string")
                return None
            reject: Optional[tuple[str, str]] = None
            ctrl_state: Optional[ClientState] = None
            listener_name = listener_label = listener_cwd = ""
            async with self._registry_lock:
                listener = self._registry.get(for_session)
                if listener is None or listener.role != shared.Role.AGENT:
                    reject = (shared.ErrorCode.UNKNOWN_PEER,
                              f"no listener for {for_session!r}")
                elif not nonce_raw or nonce_raw != listener.nonce:
                    reject = (shared.ErrorCode.UNAUTHORIZED,
                              "stale listener state; reconnect")
                else:
                    listener_name = listener.name
                    listener_label = listener.label
                    listener_cwd = listener.cwd
                    ctrl_state = ClientState(
                        session_id=str(uuid.uuid4()),
                        role=role,
                        name=listener_name,
                        label=listener_label,
                        cwd=listener_cwd,
                        pid=pid_int,
                        parent_pid=parent_pid_int,
                        container_pid=container_pid_int,
                        container_kind=container_kind,
                        container_title=container_title,
                        capabilities=capabilities,
                        nonce=nonce_raw,
                        ws=ws,
                    )
                    ctrl_state._for_session = for_session  # type: ignore[attr-defined]
            if reject is not None:
                code, message = reject
                await self._send_error(ws, code, message)
                return None
            await ws.send(json.dumps({
                "op": "welcome",
                "session_id": ctrl_state.session_id,
                "assigned_name": listener_name,
                "for_session": for_session,
                "capabilities": list(shared.SERVER_CAPABILITIES),
            }))
            return ctrl_state

        # Agent role
        sid = sid_raw or str(uuid.uuid4())
        cwd_raw = payload.get("cwd", "")
        if not isinstance(cwd_raw, str):
            cwd_raw = ""
        # Sanitize cwd before storing — it's reflected through `list_ok` and
        # rendered by helpers' table output. Prevents terminal-escape
        # injection by a hostile (or path-with-control-chars) peer.
        cwd_clean = shared.sanitize_for_stdout(cwd_raw)[:256]
        # Defer the close of any replaced ws AND error-send to AFTER lock
        # release so neither stalls other handlers that need the lock.
        old_ws_to_close = None
        reject: Optional[tuple[str, str, dict]] = None  # (code, message, extras)
        state: Optional[ClientState] = None
        await self._evict_zombie_holder(name, sid)
        async with self._registry_lock:
            existing_same_sid = self._registry.get(sid)
            if existing_same_sid is not None:
                # Reconnect-replace must prove continuity via the nonce. The
                # session_id leaks via `list_ok` and msg metadata, so anyone
                # with the token could otherwise impersonate / kick a peer
                # by reusing its session_id.
                if not nonce_raw or nonce_raw != existing_same_sid.nonce:
                    reject = (
                        shared.ErrorCode.UNAUTHORIZED,
                        "session_id is in use by another connection",
                        {},
                    )
                else:
                    old_ws_to_close = existing_same_sid.ws
                    self._registry.pop(sid, None)
            if reject is None and name:
                for existing in self._registry.values():
                    if existing.role == shared.Role.AGENT and existing.name == name:
                        candidates = [f"{name}-{i}" for i in range(2, 5)]
                        reject = (
                            shared.ErrorCode.NAME_TAKEN,
                            f"name {name!r} is taken",
                            {"candidates": candidates},
                        )
                        break
            if reject is None:
                state = ClientState(
                    session_id=sid,
                    role=role,
                    name=name,
                    label=label,
                    cwd=cwd_clean,
                    pid=pid_int,
                    parent_pid=parent_pid_int,
                    container_pid=container_pid_int,
                    container_kind=container_kind[:40] or "unknown",
                    container_title=shared.sanitize_for_stdout(container_title)[:120],
                    capabilities=capabilities,
                    nonce=nonce_raw,
                    ws=ws,
                )
                self._registry[sid] = state
                self._last_activity = time.monotonic()
        # Lock released — now do any blocking network work.
        if reject is not None:
            code, message, extras = reject
            await self._send_error(ws, code, message, **extras)
            return None
        # Before any await: from here on `list` already sees the session in the
        # registry, so the roster has to count it as back too, or a listing served
        # while the welcome or peer_joined is in flight reports it as missing.
        self._persist_session(state)
        self._agent_joined(state)
        if old_ws_to_close is not None:
            try:
                await old_ws_to_close.close(code=4000, reason="replaced")
            except Exception:
                pass
        welcome = {
            "op": "welcome",
            "session_id": sid,
            "assigned_name": name,
            "capabilities": list(shared.SERVER_CAPABILITIES),
        }
        told_at = datetime.now(tz=timezone.utc).isoformat()
        lapsed = self._lapsed_to_tell(state, told_at)
        if lapsed:
            welcome["expired"] = lapsed
        await ws.send(json.dumps(welcome))
        if lapsed:
            self._mark_told(name, told_at)
        await self._broadcast_event({"op": "peer_joined", "session_id": sid, "name": name},
                                    exclude=sid)
        self._catch_up_broadcasts(state)
        if state.role == shared.Role.AGENT:
            self._expire_undelivered(state.name)
        await self._replay_pending(state)
        return state

    async def _dispatch_loop(self, state: ClientState) -> None:
        async for raw in state.ws:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                await self._send_error(state.ws, shared.ErrorCode.UNKNOWN_OP, "malformed JSON")
                continue
            if not isinstance(payload, dict):
                await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                       "frame must be a JSON object")
                continue
            op = payload.get("op")
            if op == "ping":
                self._touch_session(state)
                await state.ws.send(json.dumps({"op": "pong"}))
            elif op == "list":
                await self._handle_list(state)
            elif op == "send":
                await self._handle_send(state, payload)
            elif op == "broadcast":
                await self._handle_broadcast(state, payload)
            elif op == "rename":
                await self._handle_rename(state, payload)
            elif op == "ack":
                await self._handle_ack(state, payload)
            elif op == "disconnect_peer":
                await self._handle_disconnect_peer(state, payload)
            elif op == "bye":
                state.left_reason = presence.STOPPED
                return
            elif op == "hello":
                await self._send_error(state.ws, shared.ErrorCode.UNKNOWN_OP, "duplicate hello")
            else:
                await self._send_error(state.ws, shared.ErrorCode.UNKNOWN_OP, f"unknown op {op!r}")

    async def _evict_zombie_holder(self, name: str, sid: str) -> None:
        """Free `name` if the connection holding it is dead.

        A client killed without a clean close (sleep, SIGKILL, a dropped
        network) leaves its registry entry behind, and the live client that
        replaces it was pushed to `name-2` while everything queued for `name`
        went nowhere. The holder is a zombie when it does not answer a protocol
        ping in time (its pid is not consulted: it may live in another pid
        namespace); anything unclear is left alone.
        """
        holder = next(
            (c for c in self._registry.values()
             if c.role == shared.Role.AGENT and c.name == name and c.session_id != sid),
            None,
        ) if name else None
        if holder is None or self._zombie_probe_seconds <= 0:
            return
        if await self._is_zombie(holder):
            await self._evict(holder, "name reclaimed")

    async def _evict(self, holder: ClientState, why: str) -> None:
        async with self._registry_lock:
            if self._registry.get(holder.session_id) is not holder:
                return
            self._registry.pop(holder.session_id, None)
            self._last_activity = time.monotonic()
        log.warning(
            "evicted zombie holder of name %r (session %s, pid %s): %s",
            holder.name, holder.session_id, holder.pid, why,
        )
        self._mark_session_disconnected(holder)
        self._agent_left(holder, presence.EVICTED)
        await self._broadcast_event(
            {"op": "peer_left", "session_id": holder.session_id}, exclude=holder.session_id,
        )
        try:
            await asyncio.wait_for(
                holder.ws.close(code=4001, reason=why), timeout=DISCONNECT_NOTICE_TIMEOUT_S,
            )
        except Exception as e:
            log.warning("closing %r failed: %s", holder.name, type(e).__name__)

    async def _is_zombie(self, holder: ClientState, timeout: Optional[float] = None) -> bool:
        async def ping() -> None:
            await (await holder.ws.ping())

        try:
            await asyncio.wait_for(
                ping(), timeout=self._zombie_probe_seconds if timeout is None else timeout,
            )
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            return True
        except Exception as e:
            log.warning("zombie probe for %r inconclusive: %s", holder.name, e)
        return False

    async def _handle_ack(self, state: ClientState, payload) -> None:
        """A listener says it printed `msg_id`: `delivered`, never `read`.

        Persistence failure is logged and leaves the row `pending`, so the
        message is pushed again later rather than counted as received.
        """
        msg_id = payload.get("msg_id")
        if not isinstance(msg_id, str) or not msg_id:
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "ack needs a msg_id")
            return
        if shared.CAP_ACK not in state.capabilities:
            await self._send_error(state.ws, shared.ErrorCode.UNKNOWN_OP,
                                   "ack was not negotiated in hello")
            return
        if self._store is None:
            return
        try:
            self._store.ack_delivery(
                message_id=msg_id, session_id=state.session_id,
                acked_at=datetime.now(tz=timezone.utc).isoformat(),
            )
        except Exception as e:
            log.warning("sqlite ack persistence failed: %s", e)

    async def _handle_disconnect_peer(self, state: ClientState, payload) -> None:
        """Drop the agent with exactly this name, on behalf of a connected session.

        No prefix matching: this closes somebody else's connection. The process
        behind it is not touched.
        """
        name = payload.get("name")
        if not isinstance(name, str) or not shared.validate_name(name):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_NAME, "invalid name")
            return
        target, reject = await self._take_agent(state, name)
        if reject is not None:
            await self._send_error(state.ws, *reject)
            return
        by = state.name or self._from_id_for(state)[:8]
        recorded = self._record_disconnect(target, by)
        self._agent_left(target, presence.DISCONNECTED)
        log.info("%r disconnected %r (session %s)", by, name, target.session_id)
        # Somebody had to drop an agent by hand: that is a rescue.
        self._rescues.note("manual", code="disconnected-agent", agent=name)
        await self._broadcast_event(
            {"op": "peer_left", "session_id": target.session_id}, exclude=target.session_id,
        )
        await self._notify_disconnected(target, by)
        try:
            await state.ws.send(json.dumps({
                "op": "disconnected_ok", "name": name, "by": by, "recorded": recorded,
                "will_reconnect": shared.CAP_DISCONNECT not in target.capabilities,
            }))
        finally:
            await target.ws.close(code=4002, reason="disconnected by request")

    async def _take_agent(
        self, state: ClientState, name: str,
    ) -> tuple[Optional[ClientState], Optional[tuple[str, str]]]:
        """Remove the named agent from the registry: (agent, None) or (None, error)."""
        async with self._registry_lock:
            if not self._listener_alive_locked(state):
                return None, (shared.ErrorCode.UNAUTHORIZED, "listener no longer connected")
            target = next(
                (c for c in self._registry.values()
                 if c.role == shared.Role.AGENT and c.name == name), None,
            )
            if target is None:
                return None, (shared.ErrorCode.UNKNOWN_PEER,
                              f"no connected agent named {name!r}")
            self._registry.pop(target.session_id, None)
            self._last_activity = time.monotonic()
            return target, None

    def _record_disconnect(self, target: ClientState, by: str) -> bool:
        if self._store is None:
            return False
        try:
            return self._store.mark_session_disconnected(
                session_id=target.session_id,
                disconnected_at=datetime.now(tz=timezone.utc).isoformat(),
                disconnected_by=by,
            )
        except Exception as e:
            log.warning("sqlite disconnect persistence failed: %s", e)
            return False

    async def _notify_disconnected(self, target: ClientState, by: str) -> None:
        """Best effort: a peer that cannot take the notice is closed anyway."""
        try:
            await asyncio.wait_for(
                target.ws.send(json.dumps({"op": "disconnected", "by": by})),
                timeout=DISCONNECT_NOTICE_TIMEOUT_S,
            )
        except (asyncio.TimeoutError, websockets.ConnectionClosed) as e:
            log.warning("disconnect notice to %r not sent: %s", target.name, type(e).__name__)

    async def _handle_list(self, state: ClientState) -> None:
        # Same liveness invariant as send/broadcast/rename: a control whose
        # listener has disappeared shouldn't be able to keep enumerating peers.
        reject: Optional[tuple[str, str]] = None
        sessions: list = []
        async with self._registry_lock:
            if not self._listener_alive_locked(state):
                reject = (shared.ErrorCode.UNAUTHORIZED, "listener no longer connected")
            else:
                sessions = [
                    {
                        "session_id": c.session_id,
                        "name": c.name,
                        "label": c.label,
                        "cwd": c.cwd,
                        "since": c.since.isoformat(),
                    }
                    for c in self._registry.values()
                    if c.role == shared.Role.AGENT
                ]
                report = self._roster.report(time.time())
        if reject is not None:
            code, message = reject
            await self._send_error(state.ws, code, message)
            return
        for entry in sessions:
            entry.update(self._attention(entry["name"]))
        receiving, ended = self._receiving({entry["name"] for entry in sessions})
        # A session that said it was over is not on its way back.
        missing = [m for m in report.missing if m.name not in ended]
        await state.ws.send(json.dumps({
            "op": "list_ok",
            "sessions": sessions,
            "partial": report.warming_up or bool(missing),
            "warming_up": report.warming_up,
            "missing": [
                {"name": m.name, "reason": m.reason, "gone_seconds": m.gone_seconds}
                for m in missing
            ],
            **receiving,
        }))

    def _receiving(self, connected: set[str]) -> tuple[dict, set[str]]:
        """Who has mail that is not getting to them. When it cannot be checked
        the answer says so instead of sending an empty list."""
        if self._store is None:
            return {"receive_checked": False}, set()
        now = datetime.now(tz=timezone.utc)
        since = (now - DEAF_WINDOW).isoformat()
        try:
            ended = self._store.ended_agents()
            live, live_complete = identity.live_names()
            deaf = presence.cannot_receive(
                undelivered=self._store.undelivered_by_name(
                    now=now.isoformat(), since=since),
                evidence=presence.Evidence(
                    connected=connected, ended=ended, live=live, live_complete=live_complete,
                    last_seen=self._store.agents_last_seen(), seen_since=since),
                unconfirmed_before=(now - UNCONFIRMED_AFTER).isoformat(),
            )
        except Exception as e:
            log.warning("sqlite receive check failed: %s", type(e).__name__)
            return {"receive_checked": False}, set()
        return {
            "receive_checked": True,
            "processes_checked": live_complete,
            "cannot_receive": [asdict(entry) for entry in deaf],
        }, ended - connected

    def _attention(self, name: str) -> dict:
        """What `list` adds about an agent that seems not to be reading."""
        if self._store is None or not name or self._unread_count <= 0:
            return {}
        now = datetime.now(tz=timezone.utc).isoformat()
        try:
            count, oldest = self._store.unanswered_for_agent(name=name, now=now)
        except Exception as e:
            log.warning("sqlite unanswered lookup failed: %s", e)
            return {}
        if not presence.looks_unread(
            count=count, oldest_at=oldest, now=now,
            min_count=self._unread_count, min_seconds=self._unread_seconds,
        ):
            return {}
        return {"unanswered": count, "unanswered_since": oldest}

    def _from_id_for(self, state: ClientState) -> str:
        if state.role == shared.Role.CONTROL:
            return getattr(state, "_for_session", state.session_id)
        return state.session_id

    def _listener_alive_locked(self, state: ClientState) -> bool:
        """Caller must hold _registry_lock. For agent role: alive iff the
        connection is open (always True from a handler's perspective; the
        handler exits on disconnect). For control role: alive iff the
        impersonated listener is still in the registry."""
        if state.role != shared.Role.CONTROL:
            return True
        listener_sid = getattr(state, "_for_session", None)
        if not listener_sid:
            return False
        return listener_sid in self._registry

    async def _resolve_send_target(
        self, state: ClientState, target: str,
    ) -> tuple[Optional[ClientState], Optional[tuple[str, str, dict]]]:
        """Combined liveness + target resolution under a single lock.
        Returns (target_state, None) on success, (None, (code, msg, extras))
        on rejection."""
        from_id = self._from_id_for(state)
        async with self._registry_lock:
            if not self._listener_alive_locked(state):
                return None, (shared.ErrorCode.UNAUTHORIZED,
                              "listener no longer connected", {})
            agents = [c for c in self._registry.values() if c.role == shared.Role.AGENT]
            # 1) exact session_id
            for c in agents:
                if c.session_id == target:
                    if c.session_id == from_id:
                        return None, (shared.ErrorCode.UNKNOWN_PEER,
                                      "cannot send to self", {})
                    return c, None
            # 2) exact name
            named = [c for c in agents if c.name]
            for c in named:
                if c.name == target:
                    if c.session_id == from_id:
                        return None, (shared.ErrorCode.UNKNOWN_PEER,
                                      "cannot send to self", {})
                    return c, None
            # 3) name prefix
            if target:
                matches = [c for c in named if c.name.startswith(target)]
                if len(matches) == 1:
                    if matches[0].session_id == from_id:
                        return None, (shared.ErrorCode.UNKNOWN_PEER,
                                      "cannot send to self", {})
                    return matches[0], None
                if len(matches) > 1:
                    return None, (shared.ErrorCode.AMBIGUOUS,
                                  f"ambiguous prefix {target!r}",
                                  {"matches": [c.name for c in matches]})
            # 4) session_id prefix (for the short-id shown in `list` output).
            #    Only kicks in if no name matched. Require ≥4 chars to avoid
            #    accidental matches.
            if target and len(target) >= 4:
                sid_matches = [c for c in agents if c.session_id.startswith(target)]
                if len(sid_matches) == 1:
                    if sid_matches[0].session_id == from_id:
                        return None, (shared.ErrorCode.UNKNOWN_PEER,
                                      "cannot send to self", {})
                    return sid_matches[0], None
                if len(sid_matches) > 1:
                    return None, (shared.ErrorCode.AMBIGUOUS,
                                  f"ambiguous session_id prefix {target!r}",
                                  {"matches": [c.session_id[:8] for c in sid_matches]})
            return None, (shared.ErrorCode.UNKNOWN_PEER,
                          f"no agent matches {target!r}", {})

    async def _resolve_broadcast_targets(
        self, state: ClientState, from_id: str,
    ) -> tuple[list, Optional[tuple[str, str]]]:
        """Combined liveness + targets snapshot. Returns (targets, None) on
        success, ([], (code, msg)) on rejection."""
        async with self._registry_lock:
            if not self._listener_alive_locked(state):
                return [], (shared.ErrorCode.UNAUTHORIZED,
                            "listener no longer connected")
            targets = [c for c in self._registry.values()
                       if c.role == shared.Role.AGENT and c.session_id != from_id]
            return targets, None

    async def _handle_send(self, state: ClientState, payload) -> None:
        text = payload.get("text", "")
        if not isinstance(text, str):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "text must be a string")
            return
        if len(text) > shared.TEXT_CAP:
            await self._send_error(state.ws, shared.ErrorCode.TEXT_TOO_LONG,
                                   "text exceeds direct send cap")
            return
        target = payload.get("to", "")
        if not isinstance(target, str):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "to must be a string")
            return
        in_reply_to = payload.get("in_reply_to_message_id")
        if in_reply_to is not None and not isinstance(in_reply_to, str):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "in_reply_to_message_id must be a string")
            return
        # Single locked phase: verify listener liveness AND resolve target,
        # so a control whose listener disappears can't slip a message
        # through between the liveness check and the send.
        target_state, reject = await self._resolve_send_target(state, target)
        if reject is not None:
            code, message, extras = reject
            if code == shared.ErrorCode.UNKNOWN_PEER and await self._queue_for_offline(
                state, target, text, in_reply_to,
            ):
                return
            await self._send_error(state.ws, code, message, **extras)
            return
        if await self._exact_offline_name_wins(state, target, target_state, text, in_reply_to):
            return
        msg = self._direct_message(
            state, target_state.name, target_state.session_id, text, in_reply_to,
        )
        await self._deliver_direct(state, target_state, msg)

    async def _exact_offline_name_wins(
        self, state: ClientState, target: str, resolved: ClientState,
        text: str, in_reply_to: Optional[str],
    ) -> bool:
        """An exact name that is known but offline beats a connected prefix match.

        With `kanon` offline and `kanon-2` connected, a send to `kanon` used to
        reach `kanon-2` through prefix resolution. A prefix is only a shortcut
        for names that cannot be addressed exactly.
        """
        if target in (resolved.name, resolved.session_id):
            return False
        return await self._queue_for_offline(state, target, text, in_reply_to)

    def _direct_message(
        self, state: ClientState, to_name: str, to_session_id: str,
        text: str, in_reply_to: Optional[str],
    ) -> dict:
        msg = {
            "op": "msg",
            "msg_id": uuid.uuid4().hex[:8],
            "from": self._from_id_for(state),
            "from_name": state.name,
            "from_label": state.label,
            "to": to_name,
            "to_session_id": to_session_id,
            "text": text,
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        }
        if in_reply_to:
            msg["in_reply_to_message_id"] = in_reply_to
        return msg

    async def _deliver_direct(self, state: ClientState, target: ClientState, msg: dict) -> None:
        """Store, push and tell the sender what actually happened.

        A message that was neither stored nor pushed is reported as an error:
        the sender must never be left believing it was accepted.
        """
        self._log_message(msg, kind="direct")
        self._agent_spoke(msg)
        persisted = self._persist_message(msg, kind="direct", recipients=[target.session_id])
        pushed = await self._safe_send(target, msg)
        self._last_activity = time.monotonic()
        if pushed:
            self._mark_consumed(target, msg["msg_id"])
            await self._send_accepted(state, msg, "delivered", persisted)
        elif persisted:
            await self._send_accepted(state, msg, "pending", persisted)
        else:
            self._record("delivery_failed", agent=target.name, message_id=msg["msg_id"])
            await self._send_error(
                state.ws, shared.ErrorCode.DELIVERY_FAILED,
                "recipient disconnected and the message could not be stored",
            )

    @staticmethod
    def _negotiate_capabilities(offered) -> frozenset:
        if not isinstance(offered, list):
            return frozenset()
        return frozenset(c for c in offered if c in shared.SERVER_CAPABILITIES)

    async def _send_accepted(
        self, state: ClientState, msg: dict, delivery: str, persisted: bool, **extras,
    ) -> None:
        """Tell an `accepted`-capable sender its message was taken. Senders that
        did not opt in keep the historical contract (silence on success)."""
        if shared.CAP_ACCEPTED not in state.capabilities:
            return
        frame = {
            "op": "accepted",
            "msg_id": msg["msg_id"],
            "to": msg.get("to", ""),
            "state": delivery,
            "persisted": persisted,
            **extras,
        }
        try:
            await state.ws.send(json.dumps(frame))
        except websockets.ConnectionClosed:
            pass

    async def _handle_broadcast(self, state: ClientState, payload) -> None:
        text = payload.get("text", "")
        if not isinstance(text, str):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "text must be a string")
            return
        if len(text) > shared.BROADCAST_TEXT_CAP:
            await self._send_error(state.ws, shared.ErrorCode.TEXT_TOO_LONG,
                                   "text exceeds broadcast cap")
            return
        in_reply_to = payload.get("in_reply_to_message_id")
        if in_reply_to is not None and not isinstance(in_reply_to, str):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "in_reply_to_message_id must be a string")
            return
        from_id = self._from_id_for(state)
        # Liveness + targets snapshot first — a stale control connection
        # whose listener has gone away should not burn a rate-limit slot.
        targets, reject = await self._resolve_broadcast_targets(state, from_id)
        if reject is not None:
            code, message = reject
            await self._send_error(state.ws, code, message)
            return
        # Rate limit keyed by listener session_id, not per-connection: helpers
        # (role=control) open a fresh connection per send and would otherwise
        # bypass the cap. Charge AFTER liveness so dead-listener attempts
        # don't consume quota.
        now = time.monotonic()
        window = self._broadcast_windows.setdefault(from_id, deque())
        while window and (now - window[0]) > 60:
            window.popleft()
        if len(window) >= shared.BROADCAST_RATE_LIMIT_PER_MIN:
            await self._send_error(state.ws, shared.ErrorCode.RATE_LIMITED,
                                   "broadcast rate limit exceeded")
            return
        window.append(now)
        msg = {
            "op": "msg",
            "msg_id": uuid.uuid4().hex[:8],
            "from": from_id,
            "from_name": state.name,
            "from_label": state.label,
            "text": text,
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        }
        if in_reply_to:
            msg["in_reply_to_message_id"] = in_reply_to
        self._log_message(msg, kind="broadcast")
        self._agent_spoke(msg)
        persisted = self._persist_message(
            msg,
            kind="broadcast",
            recipients=[target.session_id for target in targets],
        )
        reached = 0
        for target in targets:
            reached += await self._safe_send(target, msg)
        self._last_activity = time.monotonic()
        await self._send_accepted(
            state, msg, "broadcast", persisted, recipients=len(targets), reached=reached,
        )

    def _log_message(self, msg: dict, kind: str) -> None:
        """Single-writer JSONL log on the server side. Eliminates the
        previous double-write where every receiver appended the same msg.
        Rotates by size."""
        try:
            shared.secure_dir(shared.data_dir())
            path = shared.messages_log_path()
            shared.rotate_log_if_needed(
                path, shared.MESSAGES_LOG_MAX_BYTES, shared.MESSAGES_LOG_BACKUPS,
            )
            rec = {
                "ts": msg["ts"],
                "msg_id": msg["msg_id"],
                "kind": kind,
                "from": msg["from"],
                "from_name": msg["from_name"],
                "from_label": msg.get("from_label", ""),
                "to": msg.get("to", ""),
                "to_session_id": msg.get("to_session_id", ""),
                "in_reply_to_message_id": msg.get("in_reply_to_message_id", ""),
                "text": msg["text"],
            }
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass

    async def _handle_rename(self, state: ClientState, payload) -> None:
        new_name = payload.get("name", "")
        if not isinstance(new_name, str):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_PAYLOAD,
                                   "name must be a string")
            return
        if new_name and not shared.validate_name(new_name):
            await self._send_error(state.ws, shared.ErrorCode.INVALID_NAME, "invalid name")
            return
        # Resolve the listener entry to mutate. For agent role it's `state` itself;
        # for control role it's the registered listener whose session_id is `_for_session`.
        target_sid = self._from_id_for(state)
        reject: Optional[tuple[str, str]] = None  # (code, message)
        async with self._registry_lock:
            target = self._registry.get(target_sid)
            if target is None or target.role != shared.Role.AGENT:
                reject = (shared.ErrorCode.UNKNOWN_PEER, "no listener to rename")
            elif new_name:
                for c in self._registry.values():
                    if (c.session_id != target_sid and
                            c.role == shared.Role.AGENT and c.name == new_name):
                        reject = (shared.ErrorCode.NAME_TAKEN, f"name {new_name!r} is taken")
                        break
            if reject is None:
                old_name = target.name
                target.name = new_name
                if state is not target:
                    state.name = new_name
        if reject is not None:
            code, message = reject
            await self._send_error(state.ws, code, message)
            return
        if old_name != new_name:
            self._agent_left(replace(target, name=old_name), presence.RENAMED)
            self._agent_joined(target)
        await state.ws.send(json.dumps({"op": "renamed", "name": new_name}))
        await self._broadcast_event(
            {"op": "renamed", "session_id": target_sid, "name": new_name},
            exclude=target_sid,
        )

    async def _broadcast_event(self, msg: dict, exclude: Optional[str] = None) -> None:
        async with self._registry_lock:
            targets = [c for c in self._registry.values()
                       if c.role == shared.Role.AGENT and c.session_id != exclude]
        payload = json.dumps(msg)
        for c in targets:
            try:
                await c.ws.send(payload)
            except websockets.ConnectionClosed:
                pass

    async def _safe_send(self, target: ClientState, msg: dict) -> bool:
        try:
            await target.ws.send(json.dumps(msg))
        except websockets.ConnectionClosed:
            return False
        return True

    async def _unregister(self, state: ClientState) -> None:
        async with self._registry_lock:
            current = self._registry.get(state.session_id)
            if current is state:
                self._registry.pop(state.session_id, None)
                self._last_activity = time.monotonic()
                should_announce = state.role == shared.Role.AGENT
            else:
                should_announce = False
        if should_announce:
            self._mark_session_disconnected(state)
            self._agent_left(state, state.left_reason)
            await self._broadcast_event(
                {"op": "peer_left", "session_id": state.session_id},
                exclude=state.session_id,
            )

    def _persist_session(self, state: ClientState) -> None:
        if self._store is None or state.role != shared.Role.AGENT:
            return
        try:
            self._store.upsert_session(
                session_id=state.session_id,
                name=state.name,
                label=state.label,
                cwd=state.cwd,
                pid=state.pid,
                parent_pid=state.parent_pid,
                container_pid=state.container_pid,
                container_kind=state.container_kind,
                container_title=state.container_title,
                connected_at=state.since.isoformat(),
            )
        except Exception as e:
            log.warning("sqlite session persistence failed: %s", e)

    def _catch_up_broadcasts(self, state: ClientState) -> None:
        if (
            self._store is None
            or state.role != shared.Role.AGENT
            or self._broadcast_catchup_seconds <= 0
        ):
            return
        try:
            since = (
                datetime.now(tz=timezone.utc)
                - timedelta(seconds=self._broadcast_catchup_seconds)
            ).isoformat()
            self._store.catch_up_broadcasts(
                session_id=state.session_id,
                since=since,
            )
        except Exception as e:
            log.warning("sqlite broadcast catch-up failed: %s", e)

    def _direct_window_start(self) -> str:
        if self._direct_catchup_seconds <= 0:
            return ""
        return (
            datetime.now(tz=timezone.utc) - timedelta(seconds=self._direct_catchup_seconds)
        ).isoformat()

    def _backfill_inbox(self) -> None:
        """File under their recipient's name the messages owed from before the
        inbox: the replay only looks there. Until it succeeds it is retried
        before every replay; meanwhile those messages stay pending."""
        if self._store is None or self._inbox_backfilled:
            return
        try:
            added = self._store.backfill_inbox(since=self._direct_window_start())
        except Exception as e:
            log.warning("sqlite inbox backfill failed, will retry: %s", type(e).__name__)
            return
        self._inbox_backfilled = True
        if added:
            log.info("filed %d owed message(s) under their recipient's name", added)

    async def _queue_for_offline(
        self, state: ClientState, target: str, text: str, in_reply_to: Optional[str],
    ) -> bool:
        """Persist a direct for a known-but-offline agent name.

        Covers the gap while a listener is re-armed (e.g. a Claude Monitor
        that expired): instead of rejecting with UNKNOWN_PEER, the message is
        stored against the name's last session and pushed on reconnect.
        Unknown names still error so typos are not silently swallowed.
        """
        if self._store is None or not target or target == state.name:
            return False
        try:
            last_sid = self._store.latest_session_for_name(name=target)
        except Exception as e:
            log.warning("sqlite offline lookup failed: %s", e)
            return False
        if last_sid is None:
            return False
        msg = self._direct_message(state, target, last_sid, text, in_reply_to)
        self._log_message(msg, kind=policy.QUEUED_KIND)
        self._agent_spoke(msg)
        # `queued` is a promise that the message will be replayed from SQLite,
        # so it is only given once the row is really there.
        if not self._persist_message(msg, kind=policy.QUEUED_KIND, recipients=[last_sid]):
            await self._send_error(
                state.ws, shared.ErrorCode.PERSIST_FAILED,
                f"{target} is offline and the message could not be stored",
            )
            return True
        self._record("message_queued", agent=target, message_id=msg["msg_id"])
        await state.ws.send(json.dumps({"op": "queued", "msg_id": msg["msg_id"], "to": target}))
        self._last_activity = time.monotonic()
        return True

    async def _replay_pending(self, state: ClientState) -> None:
        """Push what is still owed to a (re)connected agent.

        A row is only marked after a successful push; a failed lookup or push
        leaves it pending so the next reconnect tries again.
        """
        if self._store is None or state.role != shared.Role.AGENT:
            return
        self._backfill_inbox()
        try:
            rows = self._store.pending_replay_for_agent(
                name=state.name,
                session_id=state.session_id,
                now=datetime.now(tz=timezone.utc).isoformat(),
                since=self._direct_window_start(),
            )
        except Exception as e:
            log.warning("sqlite replay lookup failed: %s", e)
            return
        for row in rows:
            msg = {
                "op": "msg",
                "msg_id": row["id"],
                "from": row["from_session_id"],
                "from_name": row["from_name"],
                "from_label": row["from_agent"] or "",
                "to": state.name,
                "to_session_id": state.session_id,
                "text": row["text"],
                "ts": row["created_at"],
                "queued": True,
            }
            if row["in_reply_to_message_id"]:
                msg["in_reply_to_message_id"] = row["in_reply_to_message_id"]
            if not await self._safe_send(state, msg):
                return
            self._mark_consumed(state, row["id"])

    def _mark_consumed(self, target: ClientState, message_id: str) -> None:
        """Record a successful websocket push.

        A listener that negotiated `ack` is marked only when its ack arrives
        (see `_handle_ack`): a push that was never printed stays owed. For the
        listeners that did not, a live stdout monitor (Claude) surfaces the
        line the moment it is printed, so the push counts as `read`;
        hook/polling hosts still have to drain, so it only counts as `delivered`.
        """
        if self._store is None or shared.CAP_ACK in target.capabilities:
            return
        now = datetime.now(tz=timezone.utc).isoformat()
        agent = policy.infer_agent(target.label, target.name)
        try:
            if policy.receive_strategy_for(agent) == LIVE_MONITOR_STRATEGY:
                self._store.mark_read(
                    message_id=message_id,
                    session_id=target.session_id, read_at=now,
                )
            else:
                self._store.mark_delivered(
                    message_id=message_id,
                    session_id=target.session_id, delivered_at=now,
                )
        except Exception as e:
            log.warning("sqlite delivery marking failed: %s", e)

    def _mark_session_disconnected(self, state: ClientState) -> None:
        if self._store is None or state.role != shared.Role.AGENT:
            return
        try:
            self._store.mark_session_disconnected(
                session_id=state.session_id,
                disconnected_at=datetime.now(tz=timezone.utc).isoformat(),
            )
        except Exception as e:
            log.warning("sqlite session disconnect persistence failed: %s", e)

    def _touch_session(self, state: ClientState) -> None:
        if self._store is None or state.role != shared.Role.AGENT:
            return
        try:
            self._store.touch_session(
                session_id=state.session_id,
                seen_at=datetime.now(tz=timezone.utc).isoformat(),
            )
        except Exception as e:
            log.warning("sqlite session heartbeat failed: %s", e)

    def _persist_message(self, msg: dict, kind: str, recipients: list[str]) -> bool:
        """Store the message in SQLite. True only when the row was committed."""
        if self._store is None:
            return False
        try:
            self._store.store_message(
                message_id=msg["msg_id"],
                kind=kind,
                from_session_id=msg["from"],
                from_name=msg["from_name"],
                from_agent=policy.infer_agent(msg.get("from_label", ""), msg.get("from_name", "")),
                text=msg["text"],
                created_at=msg["ts"],
                recipients=recipients,
                to_session_id=msg.get("to_session_id", ""),
                to_name=msg.get("to", ""),
                in_reply_to_message_id=msg.get("in_reply_to_message_id"),
                expires_at=None if kind == "broadcast" else policy.pulse_expires_at(
                    msg["text"], msg["ts"], self._pulse_ttl_seconds,
                ),
            )
        except Exception as e:
            log.warning("sqlite message persistence failed: %s", e)
            self._record(
                "persist_failed", agent=msg.get("to", ""), message_id=msg["msg_id"], code=kind,
            )
            return False
        self._apply_reply_disposition(msg)
        return True

    def _apply_reply_disposition(self, msg: dict) -> None:
        """Close the original delivery when `msg` answers it. A failure here
        must not turn an already stored message into a failed one."""
        if not msg.get("in_reply_to_message_id"):
            return
        try:
            self._store.apply_reply_disposition(
                original_message_id=msg["in_reply_to_message_id"],
                replying_session_id=msg["from"],
                reply_message_id=msg["msg_id"],
                reply_text=msg["text"],
                changed_at=msg["ts"],
            )
        except Exception as e:
            log.warning("sqlite reply disposition failed: %s", e)

    @staticmethod
    def _env_float(key: str, *, default: float) -> float:
        value = os.environ.get(key)
        if not value:
            return default
        try:
            return max(0.0, float(value))
        except ValueError:
            return default

    async def _send_error(self, ws, code: str, message: str, **extra) -> None:
        try:
            await ws.send(json.dumps({"op": "error", "code": code, "message": message, **extra}))
        except websockets.ConnectionClosed:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=shared.DEFAULT_PORT)
    parser.add_argument("--fd", type=int, default=None,
                        help="Adopt an inherited bound socket fd (set by client.py)")
    parser.add_argument("--idle-shutdown-minutes", type=float, default=10)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    # Quiet `websockets.server` INFO chatter ("connection rejected (400)"
    # etc.) — these are mostly from `is_server_up()` doing a TCP probe with
    # no Upgrade header, which is expected behavior, not a problem.
    logging.getLogger("websockets.server").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)

    sock = None
    if args.fd is not None:
        # Adopt the bound (NOT yet listening) fd. Server.serve() will write
        # identity FIRST, then listen() — closing the race where
        # wait_for_server's TCP probe sees "server up" before pidfile exists.
        sock = socket.socket(fileno=args.fd)
        sock.setblocking(False)

    srv = Server(
        host=args.host,
        port=args.port,
        idle_shutdown_minutes=args.idle_shutdown_minutes,
        sock=sock,
    )
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, srv.stop)
        except NotImplementedError:
            pass
    try:
        loop.run_until_complete(srv.serve())
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
