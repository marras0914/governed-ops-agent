"""Tests never send traces or chat messages, don't pick up a box's settings (a test that needs one sets its own fake
value), and never write to the stack's database: OPSAGENT_DB is pointed at a sibling database, `<name>_test` on the
same server, made on first use. So `pytest` on the staging box leaves the live runs, approvals and write ledger alone.

The switch happens when pytest loads this file, before any test module reads OPSAGENT_DB at import time."""

import os
from urllib.parse import quote, urlsplit, urlunsplit

import pytest

CLEARED = ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "OPSAGENT_NOTIFY", "OPSAGENT_REMOTE_HOST", "OPSAGENT_PM2_HOST", "PM2_SSH_USER", "PM2_SSH_HOST", "OPSAGENT_CLOUD_LOGS",
           "SOURCE_GIT_HOSTS", "SOURCE_GIT_TOKEN", "SOURCE_DIR", "OPSAGENT_PROPOSE_PATCHES", "OPSAGENT_OPEN_PRS",
           "SOURCE_GIT_WRITE_TOKEN", "OPSAGENT_GIT_AUTHOR_NAME", "OPSAGENT_GIT_AUTHOR_EMAIL")


def sibling_test_database(live: str) -> str:
    """The test database's connection string for a live one, creating the database if it isn't there yet."""
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    parts = conninfo_to_dict(live)
    name = parts.get("dbname") or parts.get("user") or "postgres"
    if name.endswith("_test"):
        return live
    test = f"{name}_test"
    with psycopg.connect(live, autocommit=True) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (test,)).fetchone():
            c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test)))
    url = urlsplit(live)
    if url.scheme in ("postgres", "postgresql"):  # stays a URL: some tests append ?options=... to it
        return urlunsplit(url._replace(path="/" + quote(test)))
    return make_conninfo(live, dbname=test)


if os.environ.get("OPSAGENT_DB"):
    os.environ["OPSAGENT_DB"] = sibling_test_database(os.environ["OPSAGENT_DB"])


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    for name in [k for k in os.environ if k.startswith(("TELEGRAM_", "TEAMS_"))]:
        monkeypatch.delenv(name)
