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


# The only Python types a checkpoint may turn back into. With LANGGRAPH_STRICT_MSGPACK=true (set in compose and CI),
# anything else found in the database is refused rather than imported.
ALLOWED_TYPES = [("opsagent.state", name) for name in
                 ("TriageState", "Incident", "ContainerFacts", "Diagnosis", "Proposal", "Approval", "Category", "Action")]


@contextmanager
def postgres_saver(conn: str):
    from langgraph.checkpoint.postgres import PostgresSaver
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from psycopg import Connection
    from psycopg.rows import dict_row

    # The same connection settings PostgresSaver.from_conn_string uses, plus our serializer allowlist.
    with Connection.connect(conn, autocommit=True, prepare_threshold=0, row_factory=dict_row) as c:
        saver = PostgresSaver(c, serde=JsonPlusSerializer(allowed_msgpack_modules=ALLOWED_TYPES))
        saver.setup()  # creates the checkpoint tables the first time; a no-op after
        yield saver


def config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}
