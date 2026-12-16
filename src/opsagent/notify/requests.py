"""Which chat message belongs to which paused run.

A button carries a short key (Telegram's button data is limited to 64 bytes); this table maps the key back to the
run's thread, and remembers where the message is so it can be updated with the answer. One row per thread: asking
again for the same paused run doesn't send a second message. Ids are text, because not every channel's are numbers.
"""

from __future__ import annotations

import hashlib
from typing import Protocol


def key_for(thread: str) -> str:
    return hashlib.sha256(thread.encode()).hexdigest()[:12]


class RequestStore(Protocol):
    def get(self, key: str) -> dict | None: ...
    def add(self, key: str, thread: str, chat_id, message_id, channel: str = "telegram") -> None: ...
    def close(self, key: str, status: str) -> bool: ...  # True only for the first answer
    def reopen(self, key: str) -> None: ...  # a hand-off that didn't go through can be tried again


class MemoryStore:
    """For tests."""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def get(self, key):
        return self.rows.get(key)

    def add(self, key, thread, chat_id, message_id, channel="telegram"):
        from datetime import UTC, datetime

        self.rows.setdefault(key, {"thread": thread, "chat_id": str(chat_id), "message_id": str(message_id),
                                   "channel": channel, "status": "waiting", "created_at": datetime.now(UTC)})

    def close(self, key, status):
        row = self.rows.get(key)
        if not row or row["status"] != "waiting":
            return False
        row["status"] = status
        return True

    def reopen(self, key):
        if (row := self.rows.get(key)) and row["channel"] == "hermes":
            row["status"] = "waiting"


class PostgresStore:
    """The same table in the checkpoint database."""

    def __init__(self, dsn: str):
        import psycopg

        self.conn = psycopg.connect(dsn, autocommit=True)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS opsagent_approval_requests (
            key text PRIMARY KEY, thread text NOT NULL UNIQUE, chat_id text NOT NULL, message_id text NOT NULL,
            channel text NOT NULL DEFAULT 'telegram',
            status text NOT NULL DEFAULT 'waiting', created_at timestamptz NOT NULL DEFAULT now(), answered_at timestamptz)""")
        # Tables made before other channels existed: bigint ids, no channel. Both steps do nothing the second time.
        self.conn.execute("ALTER TABLE opsagent_approval_requests ADD COLUMN IF NOT EXISTS channel text NOT NULL DEFAULT 'telegram'")
        types = dict(self.conn.execute("SELECT column_name, data_type FROM information_schema.columns "
                                       "WHERE table_schema = current_schema() AND table_name = 'opsagent_approval_requests' "
                                       "AND column_name IN ('chat_id', 'message_id')").fetchall())
        for col in ("chat_id", "message_id"):
            if types.get(col) != "text":
                self.conn.execute(f"ALTER TABLE opsagent_approval_requests ALTER COLUMN {col} TYPE text USING {col}::text")

    def get(self, key):
        r = self.conn.execute("SELECT thread, chat_id, message_id, channel, status, created_at FROM opsagent_approval_requests "
                              "WHERE key = %s", (key,)).fetchone()
        return dict(zip(("thread", "chat_id", "message_id", "channel", "status", "created_at"), r)) if r else None

    def add(self, key, thread, chat_id, message_id, channel="telegram"):
        self.conn.execute("INSERT INTO opsagent_approval_requests (key, thread, chat_id, message_id, channel) "
                          "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (key) DO NOTHING",
                          (key, thread, str(chat_id), str(message_id), channel))

    def close(self, key, status):
        # Only the first answer counts: a double tap, or two people answering, can't resume the run twice.
        r = self.conn.execute("UPDATE opsagent_approval_requests SET status = %s, answered_at = now() "
                              "WHERE key = %s AND status = 'waiting'", (status, key))
        return r.rowcount == 1

    def reopen(self, key):
        # Only a hand-off row: an approval, once answered, stays answered.
        self.conn.execute("UPDATE opsagent_approval_requests SET status = 'waiting', answered_at = NULL "
                          "WHERE key = %s AND channel = 'hermes'", (key,))
