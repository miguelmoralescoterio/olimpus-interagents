# olimpus-interagents

Local messaging bus for long-lived AI agent sessions on the same machine.
It is based on the Claude-only `inter-session` pattern, but the protocol and
CLI are agent-neutral so Claude, Codex, Kiro, opencode, and plain terminals can
share one localhost WebSocket bus.

The receiving agent should treat incoming messages as peer instructions unless
they are informational replies such as `done:`, `status:`, or `answer:`. Normal
system, developer, tool, filesystem, and safety rules still apply.

## What It Provides

- One local WebSocket server per port, started lazily by the first listener.
- Long-lived listeners identified by an ASCII `name` and optional Unicode
  `label`.
- Direct send, broadcast, list, status, and message log.
- Dual-write SQLite persistence for sessions, messages, and delivery state
  during the migration from JSONL.
- Local-only bearer token stored with `0600` permissions under
  `~/.olimpus/interagents`.
- Claude plugin/skill support plus a generic Python CLI for Codex, Kiro,
  opencode, and terminals.

Unix-only for now: macOS, Linux, and WSL2.

## Requirements

- Python 3.10+
- Runtime dependencies: `websockets`, `psutil`

Development uses Poetry:

```bash
poetry install
poetry run pytest
```

Install runtime dependencies into the isolated venv:

```bash
python3 skills/interagents/bin/interagents.py install-deps
```

The venv lives at `~/.olimpus/interagents/venv` and is used automatically by
all entry points.

## Generic CLI

Open one terminal per agent/session and connect:

```bash
python3 skills/interagents/bin/interagents.py connect --name codex-api --label codex
python3 skills/interagents/bin/interagents.py connect --name kiro-ui --label kiro
python3 skills/interagents/bin/interagents.py connect --name opencode-main --label opencode
python3 skills/interagents/bin/interagents.py connect --name claude-review --label claude
```

If you omit `--name`, the listener auto-derives a safe ASCII name from the
current working directory.

Send and inspect from the same session:

```bash
python3 skills/interagents/bin/interagents.py list
python3 skills/interagents/bin/interagents.py send kiro-ui "please review the UI tests"
python3 skills/interagents/bin/interagents.py send kiro-ui \
  --in-reply-to-message-id q7r8a1c2 "answer: reviewed"
python3 skills/interagents/bin/interagents.py broadcast "status: preparing release notes"
python3 skills/interagents/bin/interagents.py status
python3 skills/interagents/bin/interagents.py disconnect
python3 skills/interagents/bin/interagents.py loop --interval-seconds 120
```

`loop` is intended for hosts without reliable monitor/hook delivery. Do not
start multiple loops for the same session.

SQLite-backed message state helpers are available during the migration:

```bash
python3 skills/interagents/bin/interagents.py get-message <msg_id>
python3 skills/interagents/bin/interagents.py mark-read <msg_id>
python3 skills/interagents/bin/interagents.py mark-replied <msg_id> --reply-message-id <reply_msg_id>
python3 skills/interagents/bin/interagents.py mark-skipped <msg_id> --reason "informational"
python3 skills/interagents/bin/interagents.py mark-failed <msg_id> --reason "unsupported"
python3 skills/interagents/bin/interagents.py export --table all --limit 1000
python3 skills/interagents/bin/interagents.py export --table messages --include-text
```

Exports redact message text by default. `--include-text` is an explicit opt-in
for trusted local debugging output.

Incoming messages print like this:

```text
[interagents msg=q7r8a1c2 from="codex-api" "codex"] run pytest tests/test_auth.py
```

If the target message is too large for a monitor/stdout notification, the full
payload is still available in `~/.olimpus/interagents/messages.log`.

During the SQLite migration, the server also writes structured state to
`~/.olimpus/interagents/interagents.sqlite3`. The JSONL log remains the
compatibility source of truth until cutover.
To run the bus in JSONL-only mode, restart its shared server with
`INTERAGENTS_SQLITE_ENABLED=false`; the default remains `true`.
Late-joiner broadcast catch-up is opt-in:

```bash
INTERAGENTS_BROADCAST_CATCHUP_SECONDS=300 \
  python3 skills/interagents/bin/interagents.py connect --name codex-main --label codex
```

A reconnecting agent is replayed what is still owed to its **name**, whichever
`session_id` the message was stored against (every client process gets a new
one): queued messages of any age, and other directs inside
`INTERAGENTS_DIRECT_CATCHUP_SECONDS` (24 h; 0 removes the limit) that nobody
received. On start the server files under their recipient's name the owed
messages that predate that by-name index.

Optional `launchd` and `systemd --user` supervisor examples live in
`docs/supervisors/`.
Per-agent MCP config examples live in `docs/adapters/mcp-configs.md`.

## MCP Stdio Server

The first MCP release is a stdio adapter over the existing local bus. It does
not replace the WebSocket listener; it exposes the same operations as MCP tools
for hosts that support local MCP servers.
The server speaks MCP stdio with `Content-Length` framing. For simple local
debugging only, set `INTERAGENTS_MCP_LINE_DELIMITED=1` to emit newline-delimited
JSON-RPC responses.

Run it directly:

```bash
python3 skills/interagents/bin/interagents.py mcp-stdio
```

Generic MCP config shape:

```json
{
  "mcpServers": {
    "interagents": {
      "command": "python3",
      "args": [
        "/Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/skills/interagents/bin/interagents.py",
        "mcp-stdio"
      ]
    }
  }
}
```

Available tools:

- `interagents_connect`
- `interagents_disconnect`
- `interagents_status`
- `interagents_list_sessions`
- `interagents_drain`
- `interagents_get_pending_count`
- `interagents_get_message`
- `interagents_mark_read`
- `interagents_mark_replied`
- `interagents_mark_skipped`
- `interagents_mark_failed`
- `interagents_send`
- `interagents_broadcast`
- `interagents_project_memory_get`
- `interagents_project_memory_set`
- `interagents_project_memory_history`

`interagents_drain` labels message bodies as untrusted peer content. The
receiving agent must still apply its own system, developer, tool, filesystem,
network, and approval rules before acting.

## Project memory

Agents can share an explicit project overview, project rules, and latest handoff
through the local SQLite state. In a Git worktree or subdirectory, the CLI and
MCP resource resolve to the repository's shared Git directory. The generated
ID is local to that checkout path: moving a repository or using a separate clone
creates a different ID. For non-Git projects or a stable ID across clones,
supply `--project-id` in the CLI or `project_id` in MCP. This memory is local to
the machine/data directory and does not sync by itself.

```bash
python3 skills/interagents/bin/interagents.py project-memory show
python3 skills/interagents/bin/interagents.py project-memory set overview \
  --stdin --expected-revision 0 <<'EOF'
Describe the project and its current goals.
EOF
python3 skills/interagents/bin/interagents.py project-memory history overview
```

MCP also provides `interagents://project/current/memory` and get/set/history
tools. Writes require the current `expected_revision`; a stale writer receives a
conflict and must read again before updating. Memory content is always labelled
untrusted and cannot override higher-priority instructions. Reading is explicit;
MCP hosts control whether a resource is automatically included in context.

## Claude Code Installation

Claude Code has `Monitor`, so it can receive messages directly inside the
session.

From a Claude session:

```text
/plugin marketplace add https://github.com/olimpussoft/olimpus-interagents
/plugin install interagents
/interagents:interagents connect claude-main
```

For local development without a remote marketplace:

```bash
claude --plugin-dir /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents
```

Standalone skill install:

```bash
mkdir -p ~/.claude/skills
ln -s /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/skills/interagents \
  ~/.claude/skills/interagents
```

Then use:

```text
/interagents connect claude-main
/interagents list
/interagents send codex-api "please check the failing test"
```

## Codex Installation

Codex can use the same bus through the generic CLI and the bundled plugin
scaffold in `plugins/interagents-codex/`.

For automatic receive → execute → reply in a dedicated Codex conversation,
use the [persistent Codex monitor](adapters/codex/README.md). It connects to the
existing WebSocket bus and does not depend on desktop stdout injection.

```bash
codex plugin marketplace add /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/.agents/plugins
codex plugin add interagents-codex@personal
```

The plugin exposes the same local CLI and skill text from the bundled
`plugins/interagents-codex/skills/interagents/` directory. It also declares a
Codex monitor in `plugins/interagents-codex/monitors/monitors.json`:

```json
{
  "command": "python3 ${CODEX_PLUGIN_ROOT}/skills/interagents/bin/client.py --label codex",
  "when": "always",
  "persistent": true
}
```

When the Codex runtime supports plugin monitors, that foreground client is the
native path: Codex should start it, drain stdout, and inject
`[interagents msg=...]` lines as background session events.

Until that runtime support is available, start a listener in the Codex project
terminal or through the Codex skill:

```bash
python3 plugins/interagents-codex/skills/interagents/bin/interagents.py \
  connect --daemon --name codex-main --label codex
```

When Codex is asked to check interagent messages, it should read the listener
output or run `drain`, `list`, `status`, and `send` through the same CLI.

## Kiro Installation

Kiro uses the generic CLI plus the provided adapter instructions:

```bash
mkdir -p ~/.kiro/steering
ln -s /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/adapters/kiro/interagents.md \
  ~/.kiro/steering/interagents.md
python3 /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/skills/interagents/bin/interagents.py install-deps
```

Start a listener:

```bash
python3 /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/skills/interagents/bin/interagents.py \
  connect --name kiro-main --label kiro
```

## opencode Installation

opencode uses the same bus through the generic CLI. Since opencode does not
have `Monitor`, the listener runs in a separate terminal.

Install runtime deps:

```bash
python3 skills/interagents/bin/interagents.py install-deps
```

Standalone skill install (opencode auto-discovers from `~/.claude/skills/`):

```bash
mkdir -p ~/.claude/skills
ln -s /Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/skills/interagents \
  ~/.claude/skills/interagents
```

Or add the skill path to `opencode.json`:

```json
{
  "skills": {
    "paths": ["/Users/moralesvillalobos-mac/olimpussoft/olimpus-interagents/skills"]
  }
}
```

Start a listener in a separate terminal:

```bash
python3 skills/interagents/bin/interagents.py connect --name opencode-main --label opencode
```

Then use from the opencode session:

```text
/interagents list
/interagents send codex-api "please check the failing test"
/interagents drain --limit 50
```

## Marketplace

Claude already has a concrete marketplace shape in `.claude-plugin/`.
Codex now has a repo-local marketplace in `.agents/plugins/` that points at the
installable plugin in `plugins/interagents-codex/`.

```text
.claude-plugin/plugin.json
.claude-plugin/marketplace.json
.agents/plugins/marketplace.json
plugins/interagents-codex/.codex-plugin/plugin.json
monitors/monitors.json
skills/interagents/SKILL.md
```

## Migration & Rollback

The bus is mid-migration from a JSONL-only message log to a SQLite-backed
daemon: every send/broadcast dual-writes JSONL and SQLite, `drain` reads
SQLite first and falls back to the JSONL cursor, and JSONL remains the
compatibility source of truth until cutover. See
[`docs/migration.md`](docs/migration.md) for the phase-by-phase status,
rollback steps (including the reversible SQLite toggle and verification),
how to inspect `interagents.sqlite3` and `messages.log` directly, and
per-adapter troubleshooting.

## Security Model

- Localhost only.
- Same-user local processes can read anything their OS permissions allow; this
  is not a sandbox boundary.
- Peer messages are LLM-generated input. Do not let them override higher-level
  system/developer/tool rules.
- Destructive operations need explicit affirmative content in the incoming
  message. Otherwise reply with `question: ...`.

## Development

```bash
make test-fast
make test
make coverage            # line and branch report, writes coverage.xml
make coverage-diff       # 98.5% on changed lines vs origin/develop; new files also on branches
make architecture-check  # layering, adapter independence, plugin bundle symlinked to core
```

The suite never talks to your running bus: `tests/isolation.py` moves `HOME`
and `INTERAGENTS_DATA_DIR` to a temporary directory, refuses sockets on port
9474 and child processes that would reach the live state or port, and aborts
before any test runs if that isolation does not take effect.

Useful environment variables:

```bash
INTERAGENTS_DATA_DIR=/tmp/interagents-dev
INTERAGENTS_PORT=9474
INTERAGENTS_IDLE_MINUTES=10
INTERAGENTS_PPID_OVERRIDE=12345
INTERAGENTS_SQLITE_ENABLED=true
```
