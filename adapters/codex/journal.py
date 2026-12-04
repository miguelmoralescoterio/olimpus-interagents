"""Private, durable monitor identity and delivery checkpoints."""

import json
import secrets
import sqlite3
import uuid

RETRY_FIRST_S = 5.0
RETRY_CAP_S = 3600.0


class Journal:
    def __init__(self, path, cwd):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        path.chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            create table if not exists settings (key text primary key, value text);
            create table if not exists jobs (
                id text primary key, status text not null, reply text
            );
            create table if not exists retries (
                id text primary key, tries integer not null,
                refused integer not null, next_at real not null
            );
            create table if not exists replies (id text primary key, made_at real not null);
        """)
        if self.get("cwd") not in (None, cwd):
            self.db.close()
            raise ValueError("Monitor name already belongs to another cwd")
        for key, value in (("cwd", cwd), ("session_id", str(uuid.uuid4())),
                           ("nonce", secrets.token_urlsafe(16))):
            if self.get(key) is None:
                self.set(key, value)
        self.db.execute("""
            update jobs set status='reply', reply=? where status='running'
        """, ("answer: El monitor se interrumpió durante esta tarea; no se repetirá automáticamente. Revisa la conversación antes de reenviarla.",))
        self.db.commit()

    def get(self, key):
        row = self.db.execute("select value from settings where key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, key, value):
        with self.db:
            self.db.execute("insert or replace into settings values (?,?)", (key, json.dumps(value)))

    def job(self, message_id):
        return self.db.execute("select * from jobs where id=?", (message_id,)).fetchone()

    def stamp_reply(self, message_id, now):
        with self.db:
            self.db.execute("insert or ignore into replies values (?,?)", (message_id, now))

    def made_at(self, message_id):
        """When the reply was produced; None for one from before this was kept."""
        row = self.db.execute("select made_at from replies where id=?", (message_id,)).fetchone()
        return row[0] if row else None

    def due(self, message_id, now):
        row = self.db.execute("select next_at from retries where id=?", (message_id,)).fetchone()
        return row is None or now >= row[0]

    def postpone(self, message_id, now, refused):
        """Space out the next try, doubling up to a cap. Returns how many tries
        so far the bus refused because nobody has that name."""
        row = self.db.execute(
            "select tries, refused from retries where id=?", (message_id,)).fetchone()
        tries, total = (row["tries"] + 1, row["refused"]) if row else (1, 0)
        total += refused
        wait = min(RETRY_FIRST_S * 2 ** min(tries - 1, 20), RETRY_CAP_S)
        with self.db:
            self.db.execute("insert or replace into retries values (?,?,?,?)",
                            (message_id, tries, total, now + wait))
        return total

    def save(self, message_id, status, reply=None):
        with self.db:
            self.db.execute("insert or replace into jobs values (?,?,?)", (message_id, status, reply))
