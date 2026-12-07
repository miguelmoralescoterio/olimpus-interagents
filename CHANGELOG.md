# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed
- A session without its own listener no longer takes another session's identity
  (OLIMPUSSW-1675): `list --self`, `send`, `drain`, hooks and `decisions` read
  only the session's own state, never an ancestor's nor pid 1's (where a listener
  kept by launchd is filed). They now answer «not connected». A script nested in
  a plain terminal no longer finds the outer shell's listener. Client only: no
  server restart needed.

### Added
- Explicit project memory shared by local agents through SQLite: overview,
  project rules and latest handoff, with revision history and stale-write
  conflicts. CLI and MCP tools/resource are available; Git subdirectories and
  worktrees share an ID derived from the local common directory (ELUX-20).
- The listing's «proceso vivo, sin monitor» line names the pid (or every pid)
  that backs it, or says it could not check it (OLIMPUSSW-1664). Client only:
  no server restart needed.
- Coverage non-regression floors, enforced by `make test` (OLIMPUSSW-1656):
  total 92.5%, and 98.5% for `bin/interagents.py` and `bin/mcp_stdio.py`
  (see `docs/coverage.md`).
- Sweep of dead listeners' files in `clients/` (OLIMPUSSW-1639):
  `maintenance.py clean-clients [--yes]`, and on the server's retention cycle only
  with `INTERAGENTS_CLIENTS_SWEEP=1` (off by default). Trail in `events`.
- Host hooks, `bin/hook.py` (OLIMPUSSW-1586, PR11): without a live monitor each
  turn lists who wrote (never the text); `SessionEnd` records the end of the
  session. Not installed automatically (`docs/hooks/claude-settings.json`).
- Purge trail in `events` (OLIMPUSSW-1636): per table counts and cutoff, written
  in the deleting transaction, and one row per cycle saying how it ended.
  Additive columns `events.detail` and `events.cutoff` (rollback = run the
  previous build).
- `list` says who cannot receive. Additive column `agents.ended_session_id`
  (rollback = run the previous build).

### Fixed
- Pending directs now lapse (OLIMPUSSW-1654): older than 6 h
  (`INTERAGENTS_DIRECT_TTL_SECONDS`, `0` = off) they are no longer replayed,
  drained or run by the Codex monitor; the recipient is told once how many.
  `drain` had no age limit. **On the first start with this build, whatever is
  already older than 6 h stops being delivered** (the server logs the count).
  Computed at read time, nothing is deleted or restamped: changing the setting
  moves the line, so raising it brings lapsed messages back. Additive column
  `inbox.expired_notified_at` (rollback = run the previous build).
- `list` no longer reports an agent that already got its welcome as missing
  (OLIMPUSSW-1653): the roster records the return before the first await of the
  handshake, not after `welcome` and `peer_joined` are sent.
- Codex monitor: replies go to the sender's name, not its session id
  (OLIMPUSSW-1651). A reply to an ended session was retried every 5 s for ever.
  Retries now back off; a name nobody has, and a reply older than 4 h, end as
  `undeliverable`.
- Codex monitor: its `monitor.log` rotates by size, 5 MB with 3 backups
  (OLIMPUSSW-1649). It had no limit (197 MB in 3 days). A failed rotation is
  written to the log and shown by `--status`.
- Tests: a run in which something ran out of time is reported `NO CONCLUYENTE`
  and exits 75, neither pass nor failure (OLIMPUSSW-1642). Waits and helper
  commands no longer have fixed numbers (`INTERAGENTS_TEST_WAIT_S`, default
  30), and fixed sleeps used as synchronisation wait for the condition instead.
  A defect that shows as "it never happens" also reads as inconclusive: rerun on
  an idle machine, and if it repeats it is a defect.
- Regression test: reconnecting under the same name copies no deliveries
  (OLIMPUSSW-1648). The copy that filled the table was removed earlier; this
  fails if it comes back. No collector was added.
- Tests: the two-client exchange no longer hangs the suite (OLIMPUSSW-1638). It
  sent before the recipient was connected, then blocked in a `readline()` whose
  timeout was never checked. Reads of a listener now have an enforced deadline.
  The reconnect test no longer drops the connection before the welcome arrives.
- A listener survives a restart of the bus however long it takes
  (OLIMPUSSW-1634). Nobody listening, a listener it cannot verify and a cut
  handshake are retried with backoff instead of ending the monitor. The token
  still goes only to a verified server. Each reason is printed once.
- `list` no longer shows records of long-gone sessions as deaf agents
  (OLIMPUSSW-1635). `NO RECIBE` needs proof (running process or live
  connection); the rest is `SESIÓN TERMINADA`, `NO SE SABE` or one `SIN DATOS`
  count line (`list --all` names them).
- An agent whose monitor had expired could sign decisions with any `--by`.

### Known debt
- Decision identity is not authenticated. Before the inbox governs anything with
  consequences it needs a session token issued by the server.
- Decision inbox, `bin/decisions.py` (OLIMPUSSW-1586, PR7): ask, list, answer
  once, withdraw, with the time each one waited. Nobody answers their own
  question. `list` exits 0 whole, 3 partial, 1 unreadable. Additive `decisions`
  table (rollback = run the previous build); `events` gets the id only.
- Rescue registry and `bin/rescues.py` (OLIMPUSSW-1586, PR8): server starts (a
  start after an unclean death says so), stops, outages and gaps seen by the
  watchdog, `disconnect --name` and manual notes. `report` exits 1 when the
  registry cannot be read and 3 when something may be missing, never a quiet zero.
- The watchdog declares what a restore loses (`restore_window_s`, 32 minutes with
  the shipped settings): snapshots are taken every 2 minutes, verified every 30.
- Sleep and `SIGKILL` end-to-end tests with real processes.

### Changed
- Retention now runs (OLIMPUSSW-1586, PR9b). **The server deletes history older
  than 60 days**, one bounded batch every 30 minutes, never at startup. Old
  messages leave whether or not anybody read them. Back up before the first
  restart if that history matters.
  - `purge_expired` and the opt-in `INTERAGENTS_RETENTION_DAYS` are gone; the
    variable is ignored with a warning. `retention_days` is the only window.
  - `remaining` is counted no further than the batch limit
    (`remaining_capped`), instead of walking every old row on each sweep.
  - A batch is committed in slices of 500 rows, serving the bus in between.
  - Events have their own window, `events_retention_days` (180). New setting
    `purge_interval_minutes` (30) and index `events(at)`; additive, no
    `user_version` bump (rollback = run the previous build, which purges nothing).

### Added
- `bin/maintenance.py` (OLIMPUSSW-1586, PR9b), by hand only and a dry run without
  `--yes`: `vacuum` (bus stopped; replaces all snapshots with a fresh verified one)
  and `purge-pending --since --before` (never-received deliveries of a range).

### Removed
- `catch_up_direct` (OLIMPUSSW-1586, PR10): reconnecting no longer copies
  delivery rows to the new `session_id`. The replay reads by agent name, and a
  session gets its delivery row only once it receives the message. On start the
  server backfills `inbox` for owed messages stored before it existed
  (idempotent, additive; rollback = run the previous build).

### Added
- Durable `events` table and `bin/events.py` (OLIMPUSSW-1586, PR5): server start
  and stop, agents coming and going, queued, unstored and undelivered messages,
  expired pulses. Ids, names, counts and codes only; no free-text column.
  Additive table, no `user_version` bump (rollback = run the previous build).
  - A write that fails does not stop the server: it is counted in
    `events.failures.json` outside the database, and `events` exits 3.
  - `LifecycleObserver` now has its first observer. The table is not purged yet.

### Changed
- A named agent is identified by its name, not by the connection's `session_id`
  (OLIMPUSSW-1586, PR6): additive `agents` table (no `user_version` bump;
  rollback = run the previous build).
- `list` exits 3 and prints `PARCIAL:` on stderr when it may not be everybody.
- A stopping listener (SIGTERM/SIGINT) says goodbye; it is reported missing only
  if it does not return within 120 s.
- The server pings agents every 30 s and drops the ones that do not answer.
- A client no longer spawns a server when a loaded launchd job serves that host
  and port: it waits for it (OLIMPUSSW-1586, PR6b).

### Added
- `SIN LEER` mark in `list` for a connected agent that receives and sends nothing,
  and an in-process lifecycle port (`LifecycleObserver`) with no observers yet.
  Host hooks (`Stop`, `UserPromptSubmit`, `SessionStart`) are not part of it.
- Server watchdog and database snapshots (OLIMPUSSW-1586, PR6b).
  - `bin/watchdog.py`: one pass per launchd interval (120 s). Records
    `server_down`/`server_up`/`server_restarted`, clones the database, verifies
    the newest clone every 30 min and reports `verified_backup_stale` after 90.
  - Versioned launchd jobs for the server and the watchdog in
    `docs/supervisors/`. Snapshots share the database's disk.
- Disconnect another agent: `disconnect --name <agent>` (OLIMPUSSW-1586, PR9c).
  - New `disconnect_peer` op, exact name only. The target gets a `disconnected`
    notice before the close (code 4002); a listener that negotiated the
    `disconnect` capability stops instead of reconnecting. No process is killed.
  - `sessions.disconnected_by` (additive `alter table`, no `user_version` bump;
    rollback = run the previous build).
  - `disconnect.py` now parses its arguments: `--help` does nothing and an
    unknown argument is an error. Before, any argument disconnected the session.

### Fixed
- `send` and `list` printed `connect failed:` with no reason when the connection
  timed out; they now say `timed out`.
- Configurable retention of old history (OLIMPUSSW-1586, PR5a). **Nothing triggers
  it yet**: the scheduler and a manual `VACUUM` command are pending (PR5b).
  - `settings(key, value, updated_at)` with `retention_days` (60) and
    `purge_batch_limit` (5000), plus an index on `messages(created_at)`. Additive
    and idempotent, no `user_version` bump; rollback = run the previous build.
  - Port: `retention_settings()` and `purge_older_than(days, limit) -> PurgeReport`;
    `retention.sweep(store)` reads the settings on every call. `days <= 0` disables
    it; a non-integer setting deletes nothing and raises.
  - A batch never removes more than `limit` rows. `purged_undelivered` and
    `purged_unread` count, apart, the messages that reached no process and those
    delivered but never read.
  - `messages.log` is not touched. The opt-in startup purge
    (`INTERAGENTS_RETENTION_DAYS`) is unchanged.

## [0.1.7] - 2026-12-02

### Added
- By-name inbox, client ack and zombie names (OLIMPUSSW-1586, PR4; decision D3/D4).
  - `inbox(message_id, recipient_name, accepted_at, delivered_at, acked_at,
    replied_at, expires_at)`: filed by `store_message` for every direct message.
    Additive and idempotent (`create table if not exists`), **no `user_version`
    bump**: an older server never reads it and keeps opening the database.
    Rollback = run the previous build; the extra table is inert.
  - `ack` capability (hello/welcome): `client.py` offers it, sends `{"op":"ack","msg_id"}`
    after printing, and shows each `msg_id` once. The server marks an acked delivery
    `delivered` (never `read`) and stamps `acked_at`. An old listener, or an old
    server, keeps the legacy behaviour. `SKILL.md` states what an ack does not prove:
    that the model read the message.
  - `drain` returns what is filed under the listener's name for an older session of
    it; `state.py inbox` lists the states (no text). The storage port gained
    `ack_delivery`, `pending_inbox`, `inbox_for_name`, `get_message`, `mark_disposition`
    and `export_state`; `drain`, `state` and `mcp_stdio` use it instead of opening SQLite.
  - A name held by a connection that does not answer a ping within
    `INTERAGENTS_ZOMBIE_PROBE_SECONDS` (default 3, 0 = off) is released to the live
    client that asks for it; the eviction is logged and the old session is closed.
- Storage port (OLIMPUSSW-1586, PR4a): `bin/ports.py` defines `MessageStore`, what the
  server needs from a store; `storage.SqliteMessageStore` is the SQLite adapter and
  `bin/bootstrap.py` the only place that picks one (`INTERAGENTS_STORE`, default
  `sqlite`). A value this build cannot serve stops the server with an explicit
  error instead of falling back to another store. Pure message policy moved to
  `bin/policy.py` (re-exported by `storage`). No behavior change on the wire or in
  the database; no schema change.
- `make architecture-check` now also fails when the server, a port or any module
  outside `bootstrap` imports the storage adapter (the exception that listed
  `drain`, `mcp_stdio` and `state` is gone).
- `accepted` acknowledgement to the sender (OLIMPUSSW-1586, PR1), negotiated by
  `capabilities` in hello/welcome: `state=delivered|pending|broadcast` plus
  `persisted`. Senders that do not opt in keep the old contract.
- `persist_failed` and `delivery_failed` error codes.
- Timeouts for `send.py` and `list.py` (connect, hello, reply: 5 s).
- Test isolation guard (OLIMPUSSW-1586): the suite runs with a temporary `HOME`
  and data dir, refuses the live bus port, and aborts if isolation fails.
- `make coverage` and `make coverage-diff` (98.5% on changed lines; new files
  are also held to it on branches).
- `make architecture-check`: core layering, adapter independence, persistence
  and transport libraries only in their owning modules, and a check that the
  Codex plugin `bin/` and `requirements.txt` stay symlinks to the core.

- Resend on reconnect (OLIMPUSSW-1586, PR2): a direct that no session ever received
  (push failed, or sent while the listener was down) is pushed when the agent
  reconnects under the same name, inside the 24 h catch-up window. A direct some
  session already received is not pushed again.
- Pulse expiry (OLIMPUSSW-1586, PR2): a `pulse:` direct gets `expires_at`
  (`INTERAGENTS_PULSE_TTL_SECONDS`, default 3600, 0 disables). If nobody received
  it by then, its pending deliveries become `failed` with
  `failure_reason = 'expired'` and `failed_at`; the message row stays. Closed on
  reconnect, at server start and every `INTERAGENTS_EXPIRY_SWEEP_SECONDS`
  (default 300, 0 disables). No schema change.

### Changed
- Release 0.1.7 (OLIMPUSSW-1586): closes phase 1 (PR0–PR4). Published so installs
  pick up the merged code instead of a stale plugin cache.
- Codex skill (`plugins/interagents-codex/skills/interagents/SKILL.md`) documents the
  acknowledgement contract, which it had never mentioned: what `accepted`,
  `state=delivered` and `state=queued` mean, the `delivery_failed` /
  `persist_failed` errors, the `mark-*` commands, and the limit that an ack proves
  **the peer process received the message, not that its model acted on it**.
  It also warns that message bodies may carry other agents' secrets.
  The Codex skill stays a deliberate variant (own `description`, `allowed-tools:
  [Bash]` — Codex has no `Monitor`); its `bin/` is already a symlink to the root
  scripts, so no code is duplicated.
- Failure 6 (OLIMPUSSW-1586, PR4): a `queued` message some session already received
  (`delivered`/`read`) is no longer re-attached and pushed again by every new session;
  a push that was never acknowledged stays `pending` and is still owed. Replay and
  `catch_up_direct` now apply the same rule to `queued` as to plain directs.
- `send.py` offers only the `accepted` capability in hello (it never listens).
- `queued` is only answered once the message is stored in SQLite; otherwise the
  sender gets `persist_failed` (it used to be told `queued` for a message that
  was lost).
- An exact name that is known but offline now wins over a connected prefix
  match (`kanon` no longer reaches `kanon-2`).
- `send.py` prints `accepted: …` on success and exits 1 when an ack-capable bus
  stays silent; against an older bus silence still means success.
- A direct that is neither pushed nor stored is reported as `delivery_failed`
  instead of silently succeeding.

## [0.1.6] - 2026-11-03

### Added
- Offline queue for direct messages (OLIMPUSSW-1360): a direct addressed to a
  known agent name with no live listener is stored in SQLite (`kind=queued`)
  and acknowledged with `op=queued` instead of failing with `unknown_peer`.
  It is pushed on the next reconnect under that name, tagged `queued`.
- launchd supervisor template now runs the listener in the foreground with
  `KeepAlive`, keeping the bus up from login.

### Changed
- Plugin version bump to 0.1.6 (OLIMPUSSW-1386): 0.1.5 caches did not include the
  OLIMPUSSW-1360 changes below, so `/plugin` had nothing new to distribute.
- Live websocket pushes now mark the delivery `read` for live stdout monitors
  (Claude) and `delivered` for hook/polling hosts.
- `catch_up_direct` is bounded by `INTERAGENTS_DIRECT_CATCHUP_SECONDS`
  (default 24h) and skips messages already read by any session; previously
  every reconnect re-attached the whole unread history.
- `SKILL.md`: Claude `Monitor` uses `timeout_ms=1800000` (hard 30-minute cap,
  no `persistent` option), `--label claude`, and re-arms with the same
  `--name` on expiry.
