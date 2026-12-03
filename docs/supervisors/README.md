# Interagents Supervisor Examples

These examples are optional. The normal interagents flow still starts the local
server lazily from the first listener. Use a supervisor only when you want a
more persistent local bus during development.

The supervised process should run a background listener, not the MCP server.
MCP stdio remains owned by each host application.

## macOS: bus server and watchdog

| Job | Template | What it does |
| --- | --- | --- |
| `local.olimpus.interagents.server` | same name `.plist` | Runs the server. `--idle-shutdown-minutes 0` turns auto shutdown off. |
| `local.olimpus.interagents.watchdog` | same name `.plist` | One pass every `StartInterval` (120 s): outage record and database snapshot. |

While the server job is loaded and serves a client's host and port, **launchd
owns the server**: the client does not spawn one, it waits and retries. If
`launchctl` does not answer in 5 s the client also waits. Without the job,
clients spawn the server as before.

Review the paths in both templates, then install (from the repo root):

```bash
for job in server watchdog; do
  cp docs/supervisors/local.olimpus.interagents.$job.plist ~/Library/LaunchAgents/
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.olimpus.interagents.$job.plist
done
```

If a client-spawned server already holds the port, stop it before bootstrapping
the server job. Uninstall each with
`launchctl bootout gui/$(id -u)/local.olimpus.interagents.<server|watchdog>`.

Watchdog settings are the plist's `StartInterval` (snapshot interval) and
arguments `--verify-every-seconds` (1800), `--stale-after-seconds` (5400) and
`--keep` (3). Reload the job after editing. It exits 1 while the server is down,
a snapshot fails or the verified one is stale; events are in
`~/.olimpus/interagents/watchdog.log`.

### Restart the server under launchd

Only processes started from current code defer to launchd. Order matters:

1. Update the checkout, then restart **every** interagents process older than
   that: listeners, and `adapters/codex/monitor.py` (not a `client.py`).
   `ps -axo pid,lstart,command | grep interagents` shows start times. Run them
   from the checkout or a symlink to it, never from a plugin cache copy: it must
   have `bin/launchd.py`.
2. **Load the job first** (`launchctl bootstrap ...`). It fails with "Address
   already in use" while a client-spawned server holds the port; that is
   harmless, and current clients now defer.
3. Then kill that client-spawned server. launchd takes the port on its next try.
4. Verify: the pid in `lsof -nP -iTCP:9474 -sTCP:LISTEN` is the job's `pid` in
   `launchctl print gui/$(id -u)/local.olimpus.interagents.server`.
5. A listener that reconnected in the gap may have exited with `server identity
   check failed`: re-arm it.

Never `bootout` the job and then stop the server: with the job unloaded even
current clients spawn one, and they win the port.

### Snapshots: what they cover

Each pass clones the database, its WAL and shared-memory file while holding the
write lock (an APFS copy-on-write clone: milliseconds; elsewhere a full copy).
The newest one is checked with `quick_check` every 30 min and marked `.ok`; the
check runs on the clone, never on the live database.
A snapshot that passes is switched out of WAL mode, so it is one self-contained
file. Tested with SQLite 3.47.1 (the bus runtime) and 3.53.

- Covered: corruption or accidental deletion of the database, back to the last
  verified snapshot.
- Not covered: losing the machine or disk (snapshots live on it); writes after
  the snapshot; `messages.log` and the token; index/table mismatches, which
  `quick_check` does not detect.

### What a restore loses

Snapshots are taken every 2 minutes but verified every 30, and only a verified one
is restored: expect to lose **up to 32 minutes of writes**. After restoring, record
it: `python3 skills/interagents/bin/rescues.py note --what restored-snapshot`.

### Restore a verified snapshot

Pick one that has a `.ok` file next to it (it is a single file). Keep the server
job loaded so no client spawns a server meanwhile.

```bash
cd ~/.olimpus/interagents
cp backups/<stamp>.sqlite3 restore.tmp
mkdir -p before-restore && mv interagents.sqlite3 interagents.sqlite3-wal interagents.sqlite3-shm before-restore/
mv restore.tmp interagents.sqlite3
launchctl kickstart -k gui/$(id -u)/local.olimpus.interagents.server
```

## macOS launchd listener

Template: `local.olimpus.interagents.plist`

Install:

```bash
mkdir -p ~/Library/LaunchAgents
cp docs/supervisors/local.olimpus.interagents.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/local.olimpus.interagents.plist
launchctl start local.olimpus.interagents
```

Uninstall:

```bash
launchctl stop local.olimpus.interagents
launchctl unload ~/Library/LaunchAgents/local.olimpus.interagents.plist
rm ~/Library/LaunchAgents/local.olimpus.interagents.plist
```

## Linux systemd --user

Template: `olimpus-interagents.service`

Install:

```bash
mkdir -p ~/.config/systemd/user
cp docs/supervisors/olimpus-interagents.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now olimpus-interagents.service
```

Uninstall:

```bash
systemctl --user disable --now olimpus-interagents.service
rm ~/.config/systemd/user/olimpus-interagents.service
systemctl --user daemon-reload
```

## Notes

- Review and edit the `--name`, `--label`, and repo path before installing.
- The launchd listener template runs in the foreground with `KeepAlive`, so the
  bus stays up from login: it keeps the server from idle-shutting down, its
  reconnect loop re-spawns the server if it dies (unless the server job above is
  loaded, which then does that), and launchd restarts the listener if it exits. Agent monitors that expire
  (Claude `Monitor` has a 30-minute cap) only need to be re-armed with the
  same `--name`; directs sent meanwhile are queued and replayed.
- The systemd example uses `connect --daemon`, so the supervised command exits
  after spawning the actual listener. Supervisors may report the unit as
  completed; the listener remains tracked by `interagents status`.
- For a stricter always-running setup, point the supervisor directly at
  `skills/interagents/bin/client.py --name <name> --label <label>`.
