"""SQLite persistence for interagents.

JSONL remains the compatibility source of truth during the transition. This
module provides best-effort structured persistence for sessions, messages, and
per-recipient delivery state.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from bin import eventschema, shared
from bin.policy import (  # noqa: F401  (re-exported: callers and tests import them from here)
    PULSE_PREFIX,
    QUEUED_KIND,
    infer_agent,
    is_pulse,
    pulse_expires_at,
    receive_strategy_for,
)
from bin.ports import (
    Decision, EventRecord, ProjectMemoryConflict, ProjectMemoryEntry, PurgeReport,
    RetentionConfigError, RetentionSettings,
)

SCHEMA_VERSION = 2
SQLITE_ENABLED_ENV = "INTERAGENTS_SQLITE_ENABLED"
EXPIRED_REASON = "expired"
REDACTED_MESSAGE_TEXT = "<redacted; pass --include-text to export message text>"
DEFAULT_SETTINGS = {
    "retention_days": 60, "purge_batch_limit": 5000, "purge_interval_minutes": 30,
    # Longer on purpose: events are what an incident is reconstructed from.
    "events_retention_days": 180,
}
# A message leaves together with its last piece of reception evidence (inbox row
# or delivery), so a batch must fit at least those two rows to make progress.
MIN_PURGE_BATCH = 2
# How far a message got, from the evidence its rows hold.
UNDELIVERED, DELIVERED, READ = 0, 1, 2
DELIVERY_REACH = (
    f"case when delivery_state = 'read' or read_at is not null then {READ} "
    f"when delivery_state = 'delivered' then {DELIVERED} else {UNDELIVERED} end"
)


def db_path() -> Path:
    return shared.data_dir() / "interagents.sqlite3"


def sqlite_enabled() -> bool:
    """Return whether runtime SQLite persistence is enabled.

    The current dual-write behavior remains the default. Invalid values fail
    open to that default so a typo cannot silently turn persistence off.
    """
    raw = os.environ.get(SQLITE_ENABLED_ENV)
    if raw is None:
        return True
    normalized = raw.strip().lower()
    if normalized in {"0", "false", "no", "off"}:
        return False
    if normalized in {"1", "true", "yes", "on"}:
        return True
    return True


def connect(path: Path | None = None, *, force: bool = False) -> sqlite3.Connection:
    if not force and not sqlite_enabled():
        raise RuntimeError(f"SQLite persistence disabled by {SQLITE_ENABLED_ENV}")
    target = path or db_path()
    shared.secure_dir(target.parent)
    conn = sqlite3.connect(str(target))
    conn.row_factory = sqlite3.Row
    conn.execute("pragma foreign_keys = on")
    conn.execute("pragma journal_mode = wal")
    conn.execute("pragma synchronous = normal")
    migrate(conn)
    ensure_inbox(conn)
    ensure_settings(conn)
    ensure_disconnected_by(conn)
    ensure_agents(conn)
    ensure_events(conn)
    ensure_decisions(conn)
    ensure_project_memory(conn)
    try:
        shared.secure_file(target)
    except OSError:
        pass
    return conn


def export_state(
    conn: sqlite3.Connection,
    *,
    table: str = "all",
    limit: int = 1000,
    include_text: bool = False,
) -> dict[str, object]:
    """Export persisted state in a stable, secret-free JSON-ready shape."""
    allowed = {"all", "sessions", "messages", "deliveries"}
    if table not in allowed:
        raise ValueError(f"invalid export table: {table}")
    row_limit = max(1, limit)
    result: dict[str, object] = {"schema_version": SCHEMA_VERSION}

    if table in {"all", "sessions"}:
        result["sessions"] = [
            dict(row)
            for row in conn.execute(
                "select * from sessions order by connected_at asc, id asc limit ?",
                (row_limit,),
            )
        ]
    if table in {"all", "messages"}:
        messages = [
            dict(row)
            for row in conn.execute(
                "select * from messages order by seq asc limit ?",
                (row_limit,),
            )
        ]
        if not include_text:
            for message in messages:
                message["text"] = REDACTED_MESSAGE_TEXT
        result["messages"] = messages
    if table in {"all", "deliveries"}:
        result["deliveries"] = [
            dict(row)
            for row in conn.execute(
                """
                select * from message_deliveries
                order by message_id asc, session_id asc
                limit ?
                """,
                (row_limit,),
            )
        ]
    return result


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("pragma user_version").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema version {current} is newer than supported {SCHEMA_VERSION}"
        )
    if current < 1:
        _migrate_001(conn)
    if current < 2:
        _migrate_002(conn)
    if current < SCHEMA_VERSION:
        conn.execute(f"pragma user_version = {SCHEMA_VERSION}")


def ensure_inbox(conn: sqlite3.Connection) -> None:
    """Create the by-name inbox. Additive and idempotent, deliberately outside
    `user_version`: a server that predates it never reads the table, so it keeps
    opening a database that already has it (rollback = run the old build)."""
    conn.executescript(
        """
        create table if not exists inbox (
          message_id text not null references messages(id) on delete cascade,
          recipient_name text not null,
          accepted_at text not null,
          delivered_at text,
          acked_at text,
          replied_at text,
          expires_at text,
          primary key (message_id, recipient_name)
        );
        create index if not exists idx_inbox_recipient_open
          on inbox(recipient_name, delivered_at);
        """
    )
    # Only so a recipient is told once about what lapsed.
    if "expired_notified_at" not in {r[1] for r in conn.execute("pragma table_info(inbox)")}:
        with conn:
            conn.execute("alter table inbox add column expired_notified_at text")


def ensure_settings(conn: sqlite3.Connection) -> None:
    """Create the settings table and the age index retention needs. Additive and
    outside `user_version`, like the inbox. A value already set is never
    overwritten, and an up-to-date database is not written to."""
    conn.executescript(
        """
        create table if not exists settings (
          key text primary key,
          value text,
          updated_at text
        );
        create index if not exists idx_messages_created on messages(created_at);
        """
    )
    present = {row[0] for row in conn.execute("select key from settings")}
    missing = [
        (key, str(value), _utcnow().isoformat())
        for key, value in DEFAULT_SETTINGS.items() if key not in present
    ]
    if missing:
        with conn:
            conn.executemany("insert or ignore into settings values (?, ?, ?)", missing)


def ensure_disconnected_by(conn: sqlite3.Connection) -> None:
    """Add `sessions.disconnected_by`. Additive, outside `user_version` like the
    inbox: an older build names its columns and never sees it."""
    if _has_disconnected_by(conn):
        return
    try:
        conn.execute("alter table sessions add column disconnected_by text")
    except sqlite3.OperationalError:
        # Another process may have added it between the check and the alter.
        if not _has_disconnected_by(conn):
            raise


def _has_disconnected_by(conn: sqlite3.Connection) -> bool:
    return any(row[1] == "disconnected_by" for row in conn.execute("pragma table_info(sessions)"))


def ensure_agents(conn: sqlite3.Connection) -> None:
    """The identity of a named agent, which outlives its connections. Additive,
    outside `user_version` like the inbox: an older build never reads it."""
    conn.executescript(
        """
        create table if not exists agents (
          name text primary key,
          label text not null default '',
          session_id text not null,
          status text not null,
          left_reason text,
          first_seen_at text not null,
          last_seen_at text not null,
          left_at text,
          last_spoke_at text,
          connects integer not null default 1
        );
        """
    )
    columns = {row[1] for row in conn.execute("pragma table_info(agents)")}
    if "ended_session_id" not in columns:
        # The session that said it was over. It stops matching by itself when the
        # name reconnects with a new one.
        conn.execute("alter table agents add column ended_session_id text")


def mark_session_ended(
    conn: sqlite3.Connection, *, name: str, session_id: str, at: str,
) -> bool:
    with conn:
        cur = conn.execute(
            "update agents set ended_session_id = ?, last_seen_at = ? "
            "where name = ? and session_id = ?",
            (session_id, at, name, session_id),
        )
    return cur.rowcount > 0


def ended_agents(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute(
        "select name from agents where ended_session_id = session_id")}


def agents_last_seen(conn: sqlite3.Connection) -> dict[str, str]:
    return {row[0]: row[1] for row in conn.execute("select name, last_seen_at from agents")}


# Whether a message may still be delivered. A stored expiry (pulses) rules; a
# direct without one lapses by age, decided here at read time and never written.
# Parameters: now, `shared.direct_cutoff(now)`.
_LIVE = ("((m.expires_at is not null and m.expires_at >= ?) or (m.expires_at is null "
         "and (m.scope != 'direct' or m.created_at >= ?)))")
# The same for an inbox row `i`, which only holds directs.
_LIVE_INBOX = ("((i.expires_at is not null and i.expires_at >= ?) or "
               "(i.expires_at is null and i.accepted_at >= ?))")
_LAPSED_UNSEEN = (f"from inbox i where i.recipient_name = ? and i.delivered_at is null "
                  f"and i.expired_notified_at is null and not {_LIVE_INBOX}")


def expired_unnotified(conn: sqlite3.Connection, *, name: str, now: str) -> int:
    """Directs to `name` that lapsed unreceived and it has not been told about."""
    return conn.execute(
        f"select count(*) {_LAPSED_UNSEEN}", (name, now, shared.direct_cutoff(now)),
    ).fetchone()[0]


def mark_expired_notified(conn: sqlite3.Connection, *, name: str, now: str) -> int:
    with conn:
        return conn.execute(
            f"update inbox set expired_notified_at = ? where rowid in "
            f"(select i.rowid {_LAPSED_UNSEEN})",
            (now, name, now, shared.direct_cutoff(now)),
        ).rowcount


def past_ttl_owed(conn: sqlite3.Connection, *, now: str) -> int:
    """Directs nobody received that only the age limit keeps from delivery."""
    return conn.execute(
        "select count(*) from inbox where delivered_at is null and expires_at is null "
        "and accepted_at < ?", (shared.direct_cutoff(now),),
    ).fetchone()[0]


def undelivered_by_name(
    conn: sqlite3.Connection, *, now: str, since: str,
) -> dict[str, tuple[int, str]]:
    """name -> (messages filed and never received, accepted time of the oldest)."""
    rows = conn.execute(
        f"""
        select i.recipient_name, count(*), min(i.accepted_at) from inbox i
        where i.delivered_at is null and i.accepted_at >= ?
          and {_LIVE_INBOX}
        group by i.recipient_name
        """,
        (since, now, shared.direct_cutoff(now)),
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def agent_joined(
    conn: sqlite3.Connection, *, name: str, label: str, session_id: str, at: str,
) -> bool:
    """Bind `name` to its current session. True when the name was already known."""
    with conn:
        known = conn.execute("select 1 from agents where name = ?", (name,)).fetchone()
        conn.execute(
            """
            insert into agents (name, label, session_id, status, first_seen_at, last_seen_at)
            values (?, ?, ?, 'online', ?, ?)
            on conflict(name) do update set
              label = excluded.label,
              session_id = excluded.session_id,
              status = 'online',
              left_reason = null,
              left_at = null,
              last_seen_at = excluded.last_seen_at,
              connects = agents.connects + 1
            """,
            (name, label, session_id, at, at),
        )
    return known is not None


def agent_left(
    conn: sqlite3.Connection, *, name: str, session_id: str, at: str, reason: str,
) -> bool:
    """Record a departure, only if `session_id` still holds the name: the late
    close of a replaced connection must not take its successor offline."""
    with conn:
        cur = conn.execute(
            """
            update agents
            set status = 'left', left_reason = ?, left_at = ?, last_seen_at = ?
            where name = ? and session_id = ? and status = 'online'
            """,
            (reason, at, at, name, session_id),
        )
    return cur.rowcount > 0


def agent_spoke(conn: sqlite3.Connection, *, name: str, at: str) -> None:
    with conn:
        conn.execute("update agents set last_spoke_at = ? where name = ?", (at, name))


def close_orphaned_agents(conn: sqlite3.Connection, *, at: str, reason: str) -> int:
    """At server start nobody is connected yet: whoever still reads online was
    lost with the previous server."""
    with conn:
        cur = conn.execute(
            "update agents set status = 'left', left_reason = ?, left_at = ? "
            "where status = 'online'",
            (reason, at),
        )
    return cur.rowcount


def departed_agents(conn: sqlite3.Connection, *, since: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "select name, left_reason, left_at from agents "
        "where status = 'left' and left_at >= ? order by name",
        (since,),
    ))


def unanswered_for_agent(
    conn: sqlite3.Connection, *, name: str, now: str,
) -> tuple[int, str | None]:
    """Directs filed for `name` since it last sent anything: (count, oldest).

    Receipt says nothing about attention (a live listener prints and acks on its
    own), so the evidence that someone is reading is that the agent speaks.
    """
    row = conn.execute(
        f"""
        select count(*), min(i.accepted_at)
        from agents a
        join inbox i on i.recipient_name = a.name
        where a.name = ?
          and i.accepted_at > coalesce(a.last_spoke_at, a.first_seen_at)
          and {_LIVE_INBOX}
        """,
        (name, now, shared.direct_cutoff(now)),
    ).fetchone()
    return row[0], row[1]


def ensure_events(conn: sqlite3.Connection) -> None:
    """The durable event log. Additive, outside `user_version` like the inbox.
    No column holds free text."""
    conn.executescript(
        """
        create table if not exists events (
          id integer primary key autoincrement,
          at text not null,
          kind text not null,
          agent text not null default '',
          session_id text not null default '',
          message_id text not null default '',
          count integer not null default 0,
          code text not null default ''
        );
        create index if not exists idx_events_at on events(at);
        """
    )
    columns = {row[1] for row in conn.execute("pragma table_info(events)")}
    for column in ("detail", "cutoff"):
        # Additive: an older build names its columns and keeps writing.
        if column not in columns:
            conn.execute(f"alter table events add column {column} text not null default ''")


def ensure_decisions(conn: sqlite3.Connection) -> None:
    """The decision inbox. Additive, outside `user_version` like the inbox.
    Retention does not touch it."""
    conn.executescript(
        """
        create table if not exists decisions (
          id text primary key,
          asked_by text not null,
          question text not null,
          asked_at text not null,
          answered_by text not null default '',
          answer text not null default '',
          answered_at text not null default '',
          withdrawn_by text not null default '',
          withdrawn_at text not null default ''
        );
        """
    )


def ensure_project_memory(conn: sqlite3.Connection) -> None:
    """Add immutable project-memory revisions without advancing user_version.

    Older builds do not read this table and continue opening the same database,
    which makes rollback a restart with the previous build.
    """
    conn.executescript(
        """
        create table if not exists project_memory (
          project_id text not null,
          section text not null check(section in ('overview', 'rules', 'handoff')),
          revision integer not null check(revision > 0),
          content text not null,
          author text not null,
          created_at text not null,
          primary key (project_id, section, revision)
        );
        create index if not exists idx_project_memory_latest
          on project_memory(project_id, section, revision desc);
        """
    )


def _project_memory_entry(row: sqlite3.Row | None) -> ProjectMemoryEntry | None:
    return None if row is None else ProjectMemoryEntry(**dict(row))


def current_project_memory(
    conn: sqlite3.Connection, *, project_id: str, section: str,
) -> ProjectMemoryEntry | None:
    row = conn.execute(
        """
        select project_id, section, revision, content, author, created_at
        from project_memory where project_id = ? and section = ?
        order by revision desc limit 1
        """,
        (project_id, section),
    ).fetchone()
    return _project_memory_entry(row)


def project_memory_sections(
    conn: sqlite3.Connection, *, project_id: str,
) -> list[ProjectMemoryEntry]:
    rows = conn.execute(
        """
        select current.project_id, current.section, current.revision,
               current.content, current.author, current.created_at
        from project_memory as current
        join (
          select section, max(revision) as revision
          from project_memory where project_id = ? group by section
        ) as latest
          on latest.section = current.section and latest.revision = current.revision
        where current.project_id = ?
        order by current.section
        """,
        (project_id, project_id),
    ).fetchall()
    return [entry for row in rows if (entry := _project_memory_entry(row)) is not None]


def project_memory_history(
    conn: sqlite3.Connection, *, project_id: str, section: str, limit: int,
) -> list[ProjectMemoryEntry]:
    rows = conn.execute(
        """
        select project_id, section, revision, content, author, created_at
        from project_memory where project_id = ? and section = ?
        order by revision desc limit ?
        """,
        (project_id, section, limit),
    ).fetchall()
    return [entry for row in rows if (entry := _project_memory_entry(row)) is not None]


_OPEN = "answered_at = '' and withdrawn_at = ''"


class SqliteDecisions:
    """`ports.DecisionStore` over one SQLite connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    @classmethod
    def open_if_present(cls) -> "SqliteDecisions | None":
        if not sqlite_enabled() or not db_path().exists():
            return None
        return cls(connect())

    def close(self) -> None:
        self.connection.close()

    def add_decision(self, decision: Decision) -> None:
        with self.connection:
            self.connection.execute(
                "insert into decisions (id, asked_by, question, asked_at) values (?, ?, ?, ?)",
                (decision.id, decision.asked_by, decision.question, decision.asked_at),
            )

    def get_decision(self, decision_id: str) -> Decision | None:
        row = self.connection.execute(
            "select * from decisions where id = ?", (decision_id,),
        ).fetchone()
        return None if row is None else Decision(**dict(row))

    def decisions(self, *, include_closed: bool) -> list[Decision]:
        where = "" if include_closed else f"where {_OPEN}"
        rows = self.connection.execute(
            f"select * from decisions {where} order by asked_at, id",
        ).fetchall()
        return [Decision(**dict(row)) for row in rows]

    def answer_decision(self, decision_id: str, *, by: str, answer: str, at: str) -> bool:
        with self.connection:
            return self.connection.execute(
                f"update decisions set answered_by = ?, answer = ?, answered_at = ? "
                f"where id = ? and {_OPEN}",
                (by, answer, at, decision_id),
            ).rowcount == 1

    def withdraw_decision(self, decision_id: str, *, by: str, at: str) -> bool:
        with self.connection:
            return self.connection.execute(
                f"update decisions set withdrawn_by = ?, withdrawn_at = ? "
                f"where id = ? and {_OPEN}",
                (by, at, decision_id),
            ).rowcount == 1


class SqliteProjectMemoryStore:
    """Versioned project memory over the shared SQLite database."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    @classmethod
    def open(cls, path: Path | None = None) -> "SqliteProjectMemoryStore":
        return cls(connect(path))

    @classmethod
    def open_if_present(cls) -> "SqliteProjectMemoryStore | None":
        if not sqlite_enabled() or not db_path().exists():
            return None
        return cls.open()

    def close(self) -> None:
        self.connection.close()

    def current(self, project_id: str, section: str) -> ProjectMemoryEntry | None:
        return current_project_memory(
            self.connection, project_id=project_id, section=section,
        )

    def sections(self, project_id: str) -> list[ProjectMemoryEntry]:
        return project_memory_sections(self.connection, project_id=project_id)

    def history(
        self, project_id: str, section: str, limit: int,
    ) -> list[ProjectMemoryEntry]:
        return project_memory_history(
            self.connection, project_id=project_id, section=section, limit=limit,
        )

    def save(
        self,
        *,
        project_id: str,
        section: str,
        content: str,
        author: str,
        expected_revision: int,
        changed_at: str,
    ) -> ProjectMemoryEntry:
        conn = self.connection
        conn.execute("begin immediate")
        try:
            row = conn.execute(
                "select max(revision) from project_memory where project_id = ? and section = ?",
                (project_id, section),
            ).fetchone()
            actual_revision = int(row[0] or 0)
            if actual_revision != expected_revision:
                raise ProjectMemoryConflict(expected_revision, actual_revision)
            next_revision = actual_revision + 1
            conn.execute(
                """
                insert into project_memory
                  (project_id, section, revision, content, author, created_at)
                values (?, ?, ?, ?, ?, ?)
                """,
                (project_id, section, next_revision, content, author, changed_at),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return ProjectMemoryEntry(
            project_id=project_id,
            section=section,
            revision=next_revision,
            content=content,
            author=author,
            created_at=changed_at,
        )


def record_event(conn: sqlite3.Connection, event: EventRecord) -> None:
    with conn:
        _insert_event(conn, event)


def _insert_event(conn: sqlite3.Connection, event: EventRecord) -> None:
    """In the caller's transaction."""
    eventschema.validate(
        kind=event.kind, agent=event.agent, session_id=event.session_id,
        message_id=event.message_id, count=event.count, code=event.code,
        detail=event.detail, cutoff=event.cutoff,
    )
    conn.execute(
        "insert into events (at, kind, agent, session_id, message_id, count, code, "
        "detail, cutoff) values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event.at, event.kind, event.agent, event.session_id, event.message_id,
         event.count, event.code, event.detail, event.cutoff),
    )


def _note_deleted(
    conn: sqlite3.Connection, counts: Counter, tables: tuple[str, ...], cutoff: str,
) -> None:
    """The row that accounts for a deletion, inside the same transaction: if it
    cannot be written, nothing is deleted."""
    total = sum(counts.values())
    if total:
        _insert_event(conn, EventRecord(
            kind="purge_deleted", at=_utcnow().isoformat(), count=total,
            detail=eventschema.table_counts(tables, counts), cutoff=cutoff,
        ))


def recent_events(conn: sqlite3.Connection, *, limit: int) -> list[EventRecord]:
    """The latest `limit` events, newest first, walking the primary key."""
    return [
        EventRecord(**dict(row)) for row in conn.execute(
            "select kind, at, agent, session_id, message_id, count, code, detail, cutoff "
            "from events order by id desc limit ?",
            (max(0, limit),),
        )
    ]


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


def retention_settings(conn: sqlite3.Connection) -> RetentionSettings:
    """Read the current values. A missing row means the default; a value that is
    not an integer raises, so a typo never turns into a deletion."""
    stored = dict(conn.execute("select key, value from settings").fetchall())
    return RetentionSettings(
        days=_int_setting(stored, "retention_days"),
        batch_limit=_int_setting(stored, "purge_batch_limit"),
        interval_minutes=_int_setting(stored, "purge_interval_minutes"),
        events_days=_int_setting(stored, "events_retention_days"),
    )


def _int_setting(stored: dict, key: str) -> int:
    if key not in stored:
        return DEFAULT_SETTINGS[key]
    try:
        return int(str(stored[key]).strip())
    except ValueError:
        raise RetentionConfigError(f"setting '{key}' is not an integer") from None


def purge_older_than(conn: sqlite3.Connection, *, days: int, limit: int) -> PurgeReport:
    """Delete at most `limit` rows of history older than `days` days.

    Oldest messages go first with their deliveries and inbox row, whether or not
    anybody received them; then old, non-active sessions nothing refers to.
    Events have their own window (`purge_events_older_than`).
    `days <= 0` disables retention. Never runs VACUUM and never touches
    `messages.log`.
    """
    if days <= 0:
        return PurgeReport()
    if limit < MIN_PURGE_BATCH:
        raise RetentionConfigError(f"purge batch limit must be at least {MIN_PURGE_BATCH}")
    started = time.monotonic()
    cutoff = (_utcnow() - timedelta(days=days)).isoformat()
    counts: Counter = Counter()
    conn.execute("begin immediate")
    with conn:
        deleted, gone = _purge_messages(conn, cutoff, limit, counts)
        counts["sessions"] = _purge_sessions(conn, cutoff, limit - deleted)
        deleted += counts["sessions"]
        _note_deleted(conn, counts, eventschema.HISTORY_TABLES, cutoff)
    remaining = _count_purgeable(conn, cutoff, limit)
    return PurgeReport(
        deleted=deleted,
        purged_unread=gone[DELIVERED],
        purged_undelivered=gone[UNDELIVERED],
        remaining=remaining,
        took_ms=int((time.monotonic() - started) * 1000),
        older_than_days=days,
        remaining_capped=remaining >= limit,
        tables=tuple((table, counts[table]) for table in eventschema.HISTORY_TABLES),
        cutoff=cutoff,
    )


def _purge_messages(
    conn: sqlite3.Connection, cutoff: str, limit: int, counts: Counter,
) -> tuple[int, Counter]:
    """(rows deleted, how many messages left at each reach)."""
    # Every message costs at least one row, so a batch never needs more than
    # `limit` of them: without this bound each sweep would load the whole backlog.
    old = conn.execute(
        "select id from messages where created_at < ? order by created_at, seq limit ?",
        (cutoff, limit),
    ).fetchall()
    deleted, gone = 0, Counter()
    for row in old:
        rows, finished, reach = _purge_message(conn, row["id"], limit - deleted, counts)
        deleted += rows
        if not finished:
            break
        gone[reach] += 1
    return deleted, gone


def _purge_message(
    conn: sqlite3.Connection, message_id: str, budget: int, counts: Counter,
) -> tuple[int, bool, int]:
    """Delete one message within `budget`: (rows deleted, message gone, reach).

    When it does not fit, the row that proves how far it got stays for the batch
    that removes the message, so a split never changes how it is counted.
    """
    deliveries, delivery_reach = conn.execute(
        f"""
        select count(*), coalesce(max({DELIVERY_REACH}), {UNDELIVERED})
        from message_deliveries where message_id = ?
        """,
        (message_id,),
    ).fetchone()
    inbox, noted = conn.execute(
        "select count(*), count(delivered_at) from inbox where message_id = ?",
        (message_id,),
    ).fetchone()
    reach = max(delivery_reach, DELIVERED if noted else UNDELIVERED)
    if deliveries + inbox + 1 <= budget:
        return _delete_message(conn, message_id, counts), True, reach
    witness_is_delivery = deliveries > 0 and delivery_reach == reach
    spare = deliveries - witness_is_delivery
    rows = _delete_deliveries(conn, message_id, min(budget, spare))
    counts["message_deliveries"] += rows
    if witness_is_delivery and rows == spare and inbox <= budget - rows:
        noted = conn.execute("delete from inbox where message_id = ?", (message_id,)).rowcount
        counts["inbox"] += noted
        rows += noted
    return rows, False, reach


def _delete_message(conn: sqlite3.Connection, message_id: str, counts: Counter) -> int:
    total = 0
    for table, column in (
        ("message_deliveries", "message_id"), ("inbox", "message_id"), ("messages", "id"),
    ):
        rows = conn.execute(f"delete from {table} where {column} = ?", (message_id,)).rowcount
        counts[table] += rows
        total += rows
    return total


def _delete_deliveries(conn: sqlite3.Connection, message_id: str, count: int) -> int:
    return conn.execute(
        f"""
        delete from message_deliveries where rowid in (
          select rowid from message_deliveries
          where message_id = ?
          order by {DELIVERY_REACH}
          limit ?
        )
        """,
        (message_id, count),
    ).rowcount


_PURGEABLE_SESSIONS = """
    from sessions
    where status != 'active'
      and last_seen_at < ?
      and id not in (select from_session_id from messages)
      and id not in (select to_session_id from messages where to_session_id is not null)
      and not exists (select 1 from message_deliveries d where d.session_id = sessions.id)
"""


def _purge_sessions(conn: sqlite3.Connection, cutoff: str, budget: int) -> int:
    return conn.execute(
        f"delete from sessions where id in (select id {_PURGEABLE_SESSIONS} limit ?)",
        (cutoff, budget),
    ).rowcount


def purge_events_older_than(conn: sqlite3.Connection, *, days: int, limit: int) -> int:
    """Delete at most `limit` events older than `days` days (`<= 0` keeps all)."""
    if days <= 0:
        return 0
    if limit < 1:
        raise RetentionConfigError("purge batch limit must be at least 1")
    cutoff = (_utcnow() - timedelta(days=days)).isoformat()
    with conn:
        deleted = conn.execute(
            "delete from events where id in (select id from events where at < ? limit ?)",
            (cutoff, limit),
        ).rowcount
        _note_deleted(conn, Counter(events=deleted), ("events",), cutoff)
    return deleted


# One row per eligible item, so each count can stop early. `cross join` keeps the
# age index on `messages` as the outer loop.
_ELIGIBLE = (
    "select 1 from messages where created_at < ?",
    *(
        f"""select 1 from messages m cross join {table} t on t.message_id = m.id
            where m.created_at < ?"""
        for table in ("message_deliveries", "inbox")
    ),
    f"select 1 {_PURGEABLE_SESSIONS}",
)


def _count_purgeable(conn: sqlite3.Connection, cutoff: str, cap: int) -> int:
    """Rows still eligible, counted no further than `cap`: an exact count walks
    every old delivery and costs seconds on each sweep."""
    total = 0
    for query in _ELIGIBLE:
        if total >= cap:
            break
        total += conn.execute(
            f"select count(*) from ({query} limit ?)", (cutoff, cap - total),
        ).fetchone()[0]
    return total


# A delivery with no trace of reception. Anything read, delivered or answered is
# evidence and never leaves through this path.
_PENDING_BETWEEN = """
    from messages m cross join message_deliveries d on d.message_id = m.id
    where m.created_at >= ? and m.created_at < ?
      and d.delivery_state = 'pending' and d.disposition = 'none'
      and d.delivered_at is null and d.read_at is null
"""


def count_pending_deliveries(conn: sqlite3.Connection, since: str, before: str) -> int:
    return conn.execute(f"select count(*) {_PENDING_BETWEEN}", (since, before)).fetchone()[0]


def purge_pending_deliveries(
    conn: sqlite3.Connection, since: str, before: str, limit: int,
) -> int:
    """Delete at most `limit` never-received deliveries of messages created in
    [since, before). Messages and inbox rows stay. Only ever run by hand."""
    with conn:
        deleted = conn.execute(
            f"""delete from message_deliveries where rowid in (
                  select d.rowid {_PENDING_BETWEEN} limit ?)""",
            (since, before, limit),
        ).rowcount
        _note_deleted(
            conn, Counter(message_deliveries=deleted), ("message_deliveries",), before)
    return deleted


def size_bytes(conn: sqlite3.Connection) -> int:
    pages = conn.execute("pragma page_count").fetchone()[0]
    return pages * conn.execute("pragma page_size").fetchone()[0]


def vacuum(conn: sqlite3.Connection) -> None:
    """Rewrite the database to give freed pages back. Locks it all and needs
    free disk, so nothing automatic calls this."""
    conn.execute("vacuum")
    conn.execute("pragma wal_checkpoint(truncate)")


def _migrate_001(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        create table if not exists sessions (
          id text primary key,
          name text not null,
          agent text not null,
          label text,
          profile text,
          project_name text,
          project_path text,
          cwd text,
          pid integer,
          parent_pid integer,
          container_pid integer,
          container_kind text,
          container_title text,
          capabilities_json text,
          receive_strategy text,
          status text not null,
          connected_at text not null,
          last_seen_at text not null,
          updated_at text not null,
          capabilities_updated_at text,
          disconnected_at text
        );

        create table if not exists messages (
          seq integer primary key autoincrement,
          id text not null unique,
          kind text not null,
          scope text not null,
          from_session_id text not null,
          from_name text not null,
          from_agent text,
          to_session_id text,
          to_name text,
          thread_id text,
          in_reply_to_message_id text,
          text text not null,
          expires_at text,
          created_at text not null
        );

        create table if not exists message_deliveries (
          message_id text not null,
          session_id text not null,
          delivery_state text not null default 'pending',
          disposition text not null default 'none',
          attempts integer not null default 0,
          delivered_at text,
          read_at text,
          question_sent_at text,
          replied_at text,
          skipped_at text,
          failed_at text,
          reply_message_id text,
          failure_reason text,
          primary key (message_id, session_id)
        );

        create index if not exists idx_deliveries_drain
          on message_deliveries(session_id, delivery_state, message_id);

        create index if not exists idx_messages_thread
          on messages(thread_id, seq);

        create index if not exists idx_messages_reply
          on messages(in_reply_to_message_id);
        """
    )


def _migrate_002(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        create index if not exists idx_messages_direct_recipient
          on messages(scope, to_name);
        """
    )


def capabilities_for(agent: str) -> dict[str, object]:
    return {
        "mcp_tools": True,
        "live_stdout_monitor": agent == "claude",
        "pre_turn_hook": agent in {"codex", "kiro", "cursor", "windsurf"},
        "background_loop": True,
        "can_auto_reply": True,
    }


def upsert_session(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    name: str,
    label: str,
    cwd: str,
    pid: int,
    connected_at: str,
    parent_pid: int = 0,
    container_pid: int = 0,
    container_kind: str = "unknown",
    container_title: str = "",
    last_seen_at: str | None = None,
) -> None:
    agent = infer_agent(label, name)
    project_path = cwd or ""
    project_name = Path(project_path).name if project_path else ""
    now = last_seen_at or connected_at
    conn.execute(
        """
        insert into sessions (
          id, name, agent, label, project_name, project_path, cwd, pid,
          parent_pid, container_pid, container_kind, container_title,
          capabilities_json, receive_strategy, status, connected_at,
          last_seen_at, updated_at, capabilities_updated_at, disconnected_at
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, null)
        on conflict(id) do update set
          name = excluded.name,
          agent = excluded.agent,
          label = excluded.label,
          project_name = excluded.project_name,
          project_path = excluded.project_path,
          cwd = excluded.cwd,
          pid = excluded.pid,
          parent_pid = excluded.parent_pid,
          container_pid = excluded.container_pid,
          container_kind = excluded.container_kind,
          container_title = excluded.container_title,
          capabilities_json = excluded.capabilities_json,
          receive_strategy = excluded.receive_strategy,
          status = 'active',
          last_seen_at = excluded.last_seen_at,
          updated_at = excluded.updated_at,
          capabilities_updated_at = excluded.capabilities_updated_at,
          disconnected_at = null
        """,
        (
            session_id,
            name,
            agent,
            label,
            project_name,
            project_path,
            cwd,
            pid,
            parent_pid,
            container_pid,
            container_kind,
            container_title,
            json.dumps(capabilities_for(agent), sort_keys=True),
            receive_strategy_for(agent),
            connected_at,
            now,
            now,
            now,
        ),
    )
    conn.commit()


def mark_session_disconnected(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    disconnected_at: str,
    disconnected_by: str | None = None,
) -> bool:
    """Close the session. `disconnected_by` names who asked for it; it records
    the last such request, so neither a later close nor a reconnect erases it."""
    cur = conn.execute(
        """
        update sessions
        set status = 'disconnected',
            disconnected_at = ?,
            updated_at = ?,
            last_seen_at = ?,
            disconnected_by = coalesce(?, disconnected_by)
        where id = ?
        """,
        (disconnected_at, disconnected_at, disconnected_at, disconnected_by, session_id),
    )
    conn.commit()
    return cur.rowcount > 0


def touch_session(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    seen_at: str,
) -> bool:
    cur = conn.execute(
        """
        update sessions
        set last_seen_at = ?,
            updated_at = ?
        where id = ?
          and status = 'active'
        """,
        (seen_at, seen_at, session_id),
    )
    conn.commit()
    return cur.rowcount > 0


def mark_stale_sessions(
    conn: sqlite3.Connection,
    *,
    checked_at: str,
    grace_seconds: float,
) -> int:
    checked = datetime.fromisoformat(checked_at)
    stale_ids: list[str] = []
    for row in conn.execute(
        "select id, pid, last_seen_at from sessions where status = 'active'"
    ):
        try:
            pid = int(row["pid"] or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid > 0 and shared.safe_pid_alive(pid):
            continue
        try:
            last_seen = datetime.fromisoformat(row["last_seen_at"])
        except (TypeError, ValueError):
            last_seen = checked
        if (checked - last_seen).total_seconds() >= grace_seconds:
            stale_ids.append(row["id"])
    if not stale_ids:
        return 0
    with conn:
        conn.executemany(
            """
            update sessions
            set status = 'stale',
                updated_at = ?,
                disconnected_at = coalesce(disconnected_at, ?)
            where id = ?
            """,
            [(checked_at, checked_at, session_id) for session_id in stale_ids],
        )
    return len(stale_ids)


def store_message(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    kind: str,
    from_session_id: str,
    from_name: str,
    from_agent: str | None,
    text: str,
    created_at: str,
    recipients: Iterable[str],
    to_session_id: str = "",
    to_name: str = "",
    thread_id: str | None = None,
    in_reply_to_message_id: str | None = None,
    expires_at: str | None = None,
) -> None:
    scope = "broadcast" if kind == "broadcast" else "direct"
    with conn:
        conn.execute(
            """
            insert or ignore into messages (
              id, kind, scope, from_session_id, from_name, from_agent,
              to_session_id, to_name, thread_id, in_reply_to_message_id,
              text, expires_at, created_at
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                message_id,
                kind,
                scope,
                from_session_id,
                from_name,
                from_agent,
                to_session_id or None,
                to_name or None,
                thread_id,
                in_reply_to_message_id,
                text,
                expires_at,
                created_at,
            ),
        )
        for recipient in recipients:
            conn.execute(
                """
                insert or ignore into message_deliveries (
                  message_id, session_id, delivery_state, disposition
                ) values (?, ?, 'pending', 'none')
                """,
                (message_id, recipient),
            )
        if scope == "direct" and to_name:
            conn.execute(
                """
                insert or ignore into inbox (
                  message_id, recipient_name, accepted_at, expires_at
                ) values (?, ?, ?, ?)
                """,
                (message_id, to_name, created_at, expires_at),
            )


def drain_pending(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    limit: int = 50,
    include_delivered: bool = True,
) -> list[sqlite3.Row]:
    states = ("pending", "delivered") if include_delivered else ("pending",)
    placeholders = ",".join("?" for _ in states)
    return list(
        conn.execute(
            f"""
            select m.*
            from messages m
            join message_deliveries d on d.message_id = m.id
            where d.session_id = ?
              and d.delivery_state in ({placeholders})
            order by m.created_at asc, m.seq asc
            limit ?
            """,
            (session_id, *states, max(1, limit)),
        )
    )


def get_message(conn: sqlite3.Connection, *, message_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "select * from messages where id = ?",
        (message_id,),
    ).fetchone()


def mark_delivered(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    session_id: str,
    delivered_at: str,
) -> bool:
    _adopt_inbox_delivery(conn, message_id, session_id)
    cur = conn.execute(
        """
        update message_deliveries
        set delivery_state = case
              when delivery_state = 'pending' then 'delivered'
              else delivery_state
            end,
            delivered_at = coalesce(delivered_at, ?)
        where message_id = ?
          and session_id = ?
        """,
        (delivered_at, message_id, session_id),
    )
    if cur.rowcount > 0:
        _note_inbox(conn, message_id, delivered_at=delivered_at)
    conn.commit()
    return cur.rowcount > 0


def ack_delivery(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    session_id: str,
    acked_at: str,
) -> bool:
    """Record that the client process printed the message (never that the model read it).

    The delivery becomes `delivered` (a `read` one is not downgraded) and the
    inbox row gets `delivered_at` and `acked_at`. Returns False when this
    session has no delivery of the message and may not adopt one.
    """
    _adopt_inbox_delivery(conn, message_id, session_id)
    cur = conn.execute(
        """
        update message_deliveries
        set delivery_state = case
              when delivery_state = 'pending' then 'delivered'
              else delivery_state
            end,
            delivered_at = coalesce(delivered_at, ?)
        where message_id = ?
          and session_id = ?
          and delivery_state in ('pending', 'delivered', 'read')
        """,
        (acked_at, message_id, session_id),
    )
    if cur.rowcount > 0:
        _note_inbox(conn, message_id, delivered_at=acked_at, acked_at=acked_at)
    conn.commit()
    return cur.rowcount > 0


def _adopt_inbox_delivery(conn: sqlite3.Connection, message_id: str, session_id: str) -> None:
    """Give a session the delivery of a message filed under its name.

    A message queued for `kanon` is stored against the session that held the
    name then. A later session with the same name finds it in the inbox but owns
    no delivery row yet; only a session registered under the inbox's recipient
    name may adopt it.
    """
    conn.execute(
        """
        insert or ignore into message_deliveries (
          message_id, session_id, delivery_state, disposition
        )
        select i.message_id, s.id, 'pending', 'none'
        from inbox i
        join sessions s on s.name = i.recipient_name
        where i.message_id = ? and s.id = ?
        """,
        (message_id, session_id),
    )


def _note_inbox(
    conn: sqlite3.Connection,
    message_id: str,
    *,
    delivered_at: str | None = None,
    acked_at: str | None = None,
    replied_at: str | None = None,
) -> None:
    """Stamp the inbox row once: an earlier timestamp is never overwritten."""
    conn.execute(
        """
        update inbox
        set delivered_at = coalesce(delivered_at, ?),
            acked_at = coalesce(acked_at, ?),
            replied_at = coalesce(replied_at, ?)
        where message_id = ?
        """,
        (delivered_at, acked_at, replied_at, message_id),
    )


def mark_transport_failed(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    session_id: str,
    failed_at: str,
    failure_reason: str,
) -> bool:
    cur = conn.execute(
        """
        update message_deliveries
        set delivery_state = 'failed',
            attempts = attempts + 1,
            failed_at = ?,
            failure_reason = ?
        where message_id = ?
          and session_id = ?
          and disposition = 'none'
        """,
        (failed_at, failure_reason, message_id, session_id),
    )
    conn.commit()
    return cur.rowcount > 0


def retry_transport_failures(
    conn: sqlite3.Connection,
    *,
    max_attempts: int,
) -> int:
    cur = conn.execute(
        """
        update message_deliveries
        set delivery_state = 'pending',
            failure_reason = null
        where delivery_state = 'failed'
          and disposition = 'none'
          and attempts < ?
        """,
        (max_attempts,),
    )
    conn.commit()
    return cur.rowcount


def mark_read(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    session_id: str,
    read_at: str,
) -> bool:
    _adopt_inbox_delivery(conn, message_id, session_id)
    cur = conn.execute(
        """
        update message_deliveries
        set delivery_state = 'read',
            read_at = coalesce(read_at, ?),
            delivered_at = coalesce(delivered_at, ?)
        where message_id = ?
          and session_id = ?
          and delivery_state in ('pending', 'delivered', 'read')
        """,
        (read_at, read_at, message_id, session_id),
    )
    if cur.rowcount > 0:
        _note_inbox(conn, message_id, delivered_at=read_at)
    conn.commit()
    return cur.rowcount > 0


def mark_disposition(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    session_id: str,
    disposition: str,
    changed_at: str,
    reply_message_id: str | None = None,
    failure_reason: str | None = None,
) -> bool:
    if disposition not in {"question_sent", "replied", "skipped", "failed"}:
        raise ValueError(f"invalid disposition: {disposition}")
    timestamp_column = {
        "question_sent": "question_sent_at",
        "replied": "replied_at",
        "skipped": "skipped_at",
        "failed": "failed_at",
    }[disposition]
    _adopt_inbox_delivery(conn, message_id, session_id)
    sql = f"""
        update message_deliveries
        set delivery_state = case
              when delivery_state in ('pending', 'delivered') then 'read'
              else delivery_state
            end,
            read_at = coalesce(read_at, ?),
            disposition = ?,
            {timestamp_column} = coalesce({timestamp_column}, ?),
            reply_message_id = coalesce(?, reply_message_id),
            failure_reason = coalesce(?, failure_reason)
        where message_id = ?
          and session_id = ?
    """
    cur = conn.execute(
        sql,
        (
            changed_at,
            disposition,
            changed_at,
            reply_message_id,
            failure_reason,
            message_id,
            session_id,
        ),
    )
    if cur.rowcount > 0:
        _note_inbox(
            conn, message_id, delivered_at=changed_at,
            replied_at=changed_at if disposition == "replied" else None,
        )
    conn.commit()
    return cur.rowcount > 0


def disposition_from_reply_text(text: str) -> str | None:
    lowered = text.strip().lower()
    if lowered.startswith(("done:", "answer:")):
        return "replied"
    if lowered.startswith("question:"):
        return "question_sent"
    return None


def apply_reply_disposition(
    conn: sqlite3.Connection,
    *,
    original_message_id: str,
    replying_session_id: str,
    reply_message_id: str,
    reply_text: str,
    changed_at: str,
) -> str | None:
    disposition = disposition_from_reply_text(reply_text)
    if disposition is None:
        return None
    changed = mark_disposition(
        conn,
        message_id=original_message_id,
        session_id=replying_session_id,
        disposition=disposition,
        changed_at=changed_at,
        reply_message_id=reply_message_id,
    )
    return disposition if changed else None


def backfill_inbox(conn: sqlite3.Connection, *, since: str = "") -> int:
    """File under the recipient's name the directs still owed that predate the
    inbox. Returns how many rows were added; running it again adds none.

    A message is owed when a delivery of it is still pending and no session ever
    received it. Queued ones are owed however old; the rest only from `since`.
    The inbox is what a reconnecting agent is replayed from, so a message left
    without a row would stay pending forever.
    """
    with conn:
        cur = conn.execute(
            """
            insert or ignore into inbox (message_id, recipient_name, accepted_at, expires_at)
            select m.id, m.to_name, m.created_at, m.expires_at
            from messages m
            where m.scope = 'direct'
              and coalesce(m.to_name, '') != ''
              and (m.kind = ? or m.created_at >= ?)
              and not exists (select 1 from inbox i where i.message_id = m.id)
              and exists (
                    select 1 from message_deliveries d
                    where d.message_id = m.id and d.delivery_state = 'pending'
                  )
              and not exists (
                    select 1 from message_deliveries d2
                    where d2.message_id = m.id and d2.delivery_state in ('delivered', 'read')
                  )
            """,
            (QUEUED_KIND, since),
        )
    return cur.rowcount

def latest_session_for_name(conn: sqlite3.Connection, *, name: str) -> str | None:
    """The session that holds `name`, or held it last.

    The agent record decides; sessions are the fallback for names seen only by a
    build without it, or whose recorded session was purged.
    """
    if not name:
        return None
    held = conn.execute(
        "select s.id from agents a join sessions s on s.id = a.session_id where a.name = ?",
        (name,),
    ).fetchone()
    if held:
        return held["id"]
    row = conn.execute(
        """
        select id from sessions
        where name = ?
        order by last_seen_at desc
        limit 1
        """,
        (name,),
    ).fetchone()
    return row["id"] if row else None


def pending_replay_for_agent(
    conn: sqlite3.Connection,
    *,
    name: str,
    session_id: str,
    now: str,
    since: str = "",
    limit: int = 100,
) -> list[sqlite3.Row]:
    """Directs still owed to the agent `name`, oldest first, expired ones excluded.

    The agent is its name: which session a message was stored against does not
    matter. Two kinds qualify: offline-queued messages (any age) and plain
    directs inside `since`. Whatever some session already received
    (`delivered`/`read`) is never pushed again, queued messages included, and
    neither is one this session already closed. A row gets a delivery for
    `session_id` only once it is received (see `_adopt_inbox_delivery`).

    `cross join` pins the order: start from the name's open inbox rows. Left to
    choose, SQLite walks every direct message on each reconnect.
    """
    if not name:
        return []
    return list(
        conn.execute(
            f"""
            select m.*
            from inbox i
            cross join messages m on m.id = i.message_id
            where i.recipient_name = ?
              and i.delivered_at is null
              and m.scope = 'direct'
              and {_LIVE}
              and (m.kind = ? or (m.kind = 'direct' and m.created_at >= ?))
              and exists (
                    select 1 from message_deliveries d
                    where d.message_id = m.id and d.delivery_state = 'pending'
                  )
              and not exists (
                    select 1 from message_deliveries d2
                    where d2.message_id = m.id
                      and d2.delivery_state in ('delivered', 'read')
                  )
              and not exists (
                    select 1 from message_deliveries d3
                    where d3.message_id = m.id and d3.session_id = ?
                      and d3.delivery_state != 'pending'
                  )
            order by m.created_at asc, m.seq asc
            limit ?
            """,
            (name, now, shared.direct_cutoff(now), QUEUED_KIND, since, session_id,
             max(1, limit)),
        )
    )

def pending_inbox(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    name: str,
    now: str,
    limit: int = 50,
) -> list[sqlite3.Row]:
    """What a session still has to drain: its own pending deliveries (broadcasts
    included) plus the messages filed under its name that nobody received yet,
    expired ones excluded. Each branch starts from an indexed side table."""
    cutoff = shared.direct_cutoff(now)
    return list(
        conn.execute(
            f"""
            select m.* from messages m
            join message_deliveries d on d.message_id = m.id
            where d.session_id = ?
              and d.delivery_state = 'pending'
              and {_LIVE}
            union
            select m.* from messages m
            join inbox i on i.message_id = m.id
            where i.recipient_name = ?
              and i.delivered_at is null
              and {_LIVE}
            order by created_at asc, seq asc
            limit ?
            """,
            (session_id, now, cutoff, name, now, cutoff, max(1, limit)),
        )
    )


def inbox_for_name(
    conn: sqlite3.Connection,
    *,
    name: str,
    now: str,
    limit: int = 100,
) -> list[sqlite3.Row]:
    """The inbox of `name`, newest first, with where each message stands.

    `state` is one of accepted (stored, not received), delivered (pushed, no
    ack), acked (the client process printed it: not proof the model read it),
    processed (answered with `done:`/`answer:`) or expired (lapsed unreceived;
    the row stays as the trace). Message text is not part of the listing.
    """
    return list(
        conn.execute(
            f"""
            select i.message_id, m.from_name, m.from_agent, m.created_at,
                   i.accepted_at, i.delivered_at, i.acked_at, i.replied_at, i.expires_at,
                   case
                     when i.replied_at is not null then 'processed'
                     when i.acked_at is not null then 'acked'
                     when i.delivered_at is not null then 'delivered'
                     when not {_LIVE_INBOX} then 'expired'
                     else 'accepted'
                   end as state
            from inbox i
            join messages m on m.id = i.message_id
            where i.recipient_name = ?
            order by i.accepted_at desc, m.seq desc
            limit ?
            """,
            (now, shared.direct_cutoff(now), name, max(1, limit)),
        )
    )


def expire_undelivered(
    conn: sqlite3.Connection,
    *,
    now: str,
    name: str | None = None,
) -> list[str]:
    """Close, with a trace, the directs that expired before anyone received them.

    Each pending delivery of an expired message nobody received becomes
    `failed` with `failure_reason = 'expired'` and `failed_at`; the message row
    stays. Returns the message ids closed. A message some session already
    received is left alone.
    """
    scope = "" if name is None else "and m.to_name = ?"
    params: tuple = (now,) if name is None else (now, name)
    ids = [
        row["id"]
        for row in conn.execute(
            f"""
            select m.id
            from messages m
            where m.scope = 'direct'
              and m.expires_at is not null
              and m.expires_at < ?
              {scope}
              and exists (
                    select 1 from message_deliveries d
                    where d.message_id = m.id and d.delivery_state = 'pending'
                  )
              and not exists (
                    select 1 from message_deliveries d2
                    where d2.message_id = m.id
                      and d2.delivery_state in ('delivered', 'read')
                  )
            """,
            params,
        )
    ]
    if not ids:
        return []
    with conn:
        conn.executemany(
            """
            update message_deliveries
            set delivery_state = 'failed',
                disposition = 'failed',
                failed_at = ?,
                failure_reason = ?
            where message_id = ?
              and delivery_state = 'pending'
            """,
            [(now, EXPIRED_REASON, message_id) for message_id in ids],
        )
    return ids


def catch_up_broadcasts(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    since: str,
) -> int:
    rows = list(
        conn.execute(
            """
            select id
            from messages
            where scope = 'broadcast'
              and created_at >= ?
              and from_session_id != ?
            order by created_at asc, seq asc
            """,
            (since, session_id),
        )
    )
    if not rows:
        return 0
    with conn:
        conn.executemany(
            """
            insert or ignore into message_deliveries (
              message_id, session_id, delivery_state, disposition
            ) values (?, ?, 'pending', 'none')
            """,
            [(row["id"], session_id) for row in rows],
        )
    return len(rows)


class SqliteMessageStore:
    """`ports.MessageStore` over one SQLite connection.

    The module-level functions above stay the single implementation; this class
    only binds the connection and hides `sqlite3.Row` behind plain dicts. Call
    sites that still use those functions directly (the CLIs) see the same data.
    `connection` is exposed for tests and for those CLIs, not for the server.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    @classmethod
    def open(cls, path: Path | None = None, *, force: bool = False) -> "SqliteMessageStore":
        return cls(connect(path, force=force))

    @staticmethod
    def enabled() -> bool:
        return sqlite_enabled()

    @classmethod
    def open_if_present(cls) -> "SqliteMessageStore | None":
        """Open the existing database; None when persistence is off or none exists.

        A reader (a CLI) must not create the database it is asking about.
        """
        if not sqlite_enabled() or not db_path().exists():
            return None
        return cls.open()

    def close(self) -> None:
        self.connection.close()

    def mark_stale_sessions(self, *, checked_at: str, grace_seconds: float) -> int:
        return mark_stale_sessions(
            self.connection, checked_at=checked_at, grace_seconds=grace_seconds,
        )

    def record_event(self, event: EventRecord) -> None:
        record_event(self.connection, event)

    def recent_events(self, *, limit: int) -> list[EventRecord]:
        return recent_events(self.connection, limit=limit)

    def agent_joined(self, *, name: str, label: str, session_id: str, at: str) -> bool:
        return agent_joined(
            self.connection, name=name, label=label, session_id=session_id, at=at,
        )

    def agent_left(self, *, name: str, session_id: str, at: str, reason: str) -> bool:
        return agent_left(
            self.connection, name=name, session_id=session_id, at=at, reason=reason,
        )

    def agent_spoke(self, *, name: str, at: str) -> None:
        agent_spoke(self.connection, name=name, at=at)

    def close_orphaned_agents(self, *, at: str, reason: str) -> int:
        return close_orphaned_agents(self.connection, at=at, reason=reason)

    def departed_agents(self, *, since: str) -> list[sqlite3.Row]:
        return departed_agents(self.connection, since=since)

    def unanswered_for_agent(self, *, name: str, now: str) -> tuple[int, str | None]:
        return unanswered_for_agent(self.connection, name=name, now=now)

    def retention_settings(self) -> RetentionSettings:
        return retention_settings(self.connection)

    def purge_events_older_than(self, days: int, limit: int) -> int:
        return purge_events_older_than(self.connection, days=days, limit=limit)

    def count_pending_deliveries(self, since: str, before: str) -> int:
        return count_pending_deliveries(self.connection, since, before)

    def purge_pending_deliveries(self, since: str, before: str, limit: int) -> int:
        return purge_pending_deliveries(self.connection, since, before, limit)

    def size_bytes(self) -> int:
        return size_bytes(self.connection)

    def vacuum(self) -> None:
        vacuum(self.connection)

    def purge_older_than(self, days: int, limit: int) -> PurgeReport:
        return purge_older_than(self.connection, days=days, limit=limit)

    def expire_undelivered(self, *, now: str, name: str | None = None) -> list[str]:
        return expire_undelivered(self.connection, now=now, name=name)

    def upsert_session(
        self,
        *,
        session_id: str,
        name: str,
        label: str,
        cwd: str,
        pid: int,
        connected_at: str,
        parent_pid: int = 0,
        container_pid: int = 0,
        container_kind: str = "unknown",
        container_title: str = "",
        last_seen_at: str | None = None,
    ) -> None:
        upsert_session(
            self.connection,
            session_id=session_id,
            name=name,
            label=label,
            cwd=cwd,
            pid=pid,
            connected_at=connected_at,
            parent_pid=parent_pid,
            container_pid=container_pid,
            container_kind=container_kind,
            container_title=container_title,
            last_seen_at=last_seen_at,
        )

    def mark_session_ended(self, *, name: str, session_id: str, at: str) -> bool:
        return mark_session_ended(self.connection, name=name, session_id=session_id, at=at)

    def ended_agents(self) -> set[str]:
        return ended_agents(self.connection)

    def agents_last_seen(self) -> dict[str, str]:
        return agents_last_seen(self.connection)

    def undelivered_by_name(self, *, now: str, since: str) -> dict[str, tuple[int, str]]:
        return undelivered_by_name(self.connection, now=now, since=since)

    def expired_unnotified(self, *, name: str, now: str) -> int:
        return expired_unnotified(self.connection, name=name, now=now)

    def mark_expired_notified(self, *, name: str, now: str) -> int:
        return mark_expired_notified(self.connection, name=name, now=now)

    def past_ttl_owed(self, *, now: str) -> int:
        return past_ttl_owed(self.connection, now=now)

    def mark_session_disconnected(
        self, *, session_id: str, disconnected_at: str, disconnected_by: str | None = None,
    ) -> bool:
        return mark_session_disconnected(
            self.connection, session_id=session_id, disconnected_at=disconnected_at,
            disconnected_by=disconnected_by,
        )

    def touch_session(self, *, session_id: str, seen_at: str) -> bool:
        return touch_session(self.connection, session_id=session_id, seen_at=seen_at)

    def store_message(
        self,
        *,
        message_id: str,
        kind: str,
        from_session_id: str,
        from_name: str,
        from_agent: str | None,
        text: str,
        created_at: str,
        recipients: Iterable[str],
        to_session_id: str = "",
        to_name: str = "",
        thread_id: str | None = None,
        in_reply_to_message_id: str | None = None,
        expires_at: str | None = None,
    ) -> None:
        store_message(
            self.connection,
            message_id=message_id,
            kind=kind,
            from_session_id=from_session_id,
            from_name=from_name,
            from_agent=from_agent,
            text=text,
            created_at=created_at,
            recipients=recipients,
            to_session_id=to_session_id,
            to_name=to_name,
            thread_id=thread_id,
            in_reply_to_message_id=in_reply_to_message_id,
            expires_at=expires_at,
        )

    def catch_up_broadcasts(self, *, session_id: str, since: str) -> int:
        return catch_up_broadcasts(self.connection, session_id=session_id, since=since)

    def backfill_inbox(self, *, since: str = "") -> int:
        return backfill_inbox(self.connection, since=since)

    def latest_session_for_name(self, *, name: str) -> str | None:
        return latest_session_for_name(self.connection, name=name)

    def pending_replay_for_agent(
        self, *, name: str, session_id: str, now: str, since: str = "", limit: int = 100,
    ) -> list[dict[str, object]]:
        rows = pending_replay_for_agent(
            self.connection, name=name, session_id=session_id, now=now, since=since,
            limit=limit,
        )
        return [dict(row) for row in rows]

    def mark_delivered(self, *, message_id: str, session_id: str, delivered_at: str) -> bool:
        return mark_delivered(
            self.connection, message_id=message_id, session_id=session_id,
            delivered_at=delivered_at,
        )

    def mark_read(self, *, message_id: str, session_id: str, read_at: str) -> bool:
        return mark_read(
            self.connection, message_id=message_id, session_id=session_id, read_at=read_at,
        )

    def ack_delivery(self, *, message_id: str, session_id: str, acked_at: str) -> bool:
        return ack_delivery(
            self.connection, message_id=message_id, session_id=session_id, acked_at=acked_at,
        )

    def mark_disposition(
        self,
        *,
        message_id: str,
        session_id: str,
        disposition: str,
        changed_at: str,
        reply_message_id: str | None = None,
        failure_reason: str | None = None,
    ) -> bool:
        return mark_disposition(
            self.connection, message_id=message_id, session_id=session_id,
            disposition=disposition, changed_at=changed_at,
            reply_message_id=reply_message_id, failure_reason=failure_reason,
        )

    def pending_inbox(
        self, *, session_id: str, name: str, now: str, limit: int = 50,
    ) -> list[dict[str, object]]:
        rows = pending_inbox(
            self.connection, session_id=session_id, name=name, now=now, limit=limit,
        )
        return [dict(row) for row in rows]

    def inbox_for_name(
        self, *, name: str, now: str, limit: int = 100,
    ) -> list[dict[str, object]]:
        return [dict(row) for row in inbox_for_name(
            self.connection, name=name, now=now, limit=limit,
        )]

    def get_message(self, *, message_id: str) -> dict[str, object] | None:
        row = get_message(self.connection, message_id=message_id)
        return None if row is None else dict(row)

    def export_state(
        self, *, table: str = "all", limit: int = 1000, include_text: bool = False,
    ) -> dict[str, object]:
        return export_state(
            self.connection, table=table, limit=limit, include_text=include_text,
        )

    def apply_reply_disposition(
        self,
        *,
        original_message_id: str,
        replying_session_id: str,
        reply_message_id: str,
        reply_text: str,
        changed_at: str,
    ) -> str | None:
        return apply_reply_disposition(
            self.connection,
            original_message_id=original_message_id,
            replying_session_id=replying_session_id,
            reply_message_id=reply_message_id,
            reply_text=reply_text,
            changed_at=changed_at,
        )
