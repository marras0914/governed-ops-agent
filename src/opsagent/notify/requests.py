"""Which Telegram message belongs to which paused run.

Telegram's button data is limited to 64 bytes, so a button carries a short key; this table maps the key back to the
run's thread. One row per thread: asking again for the same paused run doesn't send a second message.
"""

from __future__ import annotations

import hashlib
from typing import Protocol


def key_for(thread: str) -> str:
    return hashlib.sha256(thread.encode()).hexdigest()[:12]


class RequestStore(Protocol):
    def get(self, key: str) -> dict | None: ...
    def add(self, key: str, thread: str, chat_id: int, message_id: int) -> None: ...
    def close(self, key: str, status: str) -> bool: ...  # True only for the first answer


class MemoryStore:
    """For tests."""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def get(self, key):
        return self.rows.get(key)

    def add(self, key, thread, chat_id, message_id):
        self.rows.setdefault(key, {"thread": thread, "chat_id": chat_id, "message_id": message_id, "status": "waiting"})

    def close(self, key, status):
        row = self.rows.get(key)
        if not row or row["status"] != "waiting":
            return False
        row["status"] = status
        return True


class PostgresStore:
    """The same table in the checkpoint database."""

    def __init__(self, dsn: str):
        import psycopg

        self.conn = psycopg.connect(dsn, autocommit=True)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS opsagent_approval_requests (
            key text PRIMARY KEY, thread text NOT NULL UNIQUE, chat_id bigint NOT NULL, message_id bigint NOT NULL,
            status text NOT NULL DEFAULT 'waiting', created_at timestamptz NOT NULL DEFAULT now(), answered_at timestamptz)""")

    def get(self, key):
        r = self.conn.execute("SELECT thread, chat_id, message_id, status FROM opsagent_approval_requests WHERE key = %s", (key,)).fetchone()
        return dict(zip(("thread", "chat_id", "message_id", "status"), r)) if r else None

    def add(self, key, thread, chat_id, message_id):
        self.conn.execute("INSERT INTO opsagent_approval_requests (key, thread, chat_id, message_id) VALUES (%s, %s, %s, %s) "
                          "ON CONFLICT (key) DO NOTHING", (key, thread, chat_id, message_id))

    def close(self, key, status):
        # Only the first answer counts: a double tap, or two people answering, can't resume the run twice.
        r = self.conn.execute("UPDATE opsagent_approval_requests SET status = %s, answered_at = now() "
                              "WHERE key = %s AND status = 'waiting'", (status, key))
        return r.rowcount == 1
