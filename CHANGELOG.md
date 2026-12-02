# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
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

### Changed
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
