"""Durable state: every step of a run is saved in Postgres, so a killed process resumes where it stopped.

The connection string comes from OPSAGENT_DB (docker-compose.yml builds it from .env on the staging box).
Runs use durability="sync": each checkpoint is written before the next step starts, so a crash loses at most the step
that was running.
"""

from __future__ import annotations

import os
from contextlib import contextmanager

DURABILITY = "sync"


def dsn() -> str | None:
    return os.environ.get("OPSAGENT_DB") or None


@contextmanager
def postgres_saver(conn: str):
    from langgraph.checkpoint.postgres import PostgresSaver

    with PostgresSaver.from_conn_string(conn) as saver:
        saver.setup()  # creates the checkpoint tables the first time; a no-op after
        yield saver


def config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}
