"""The tests' database is never the stack's: conftest.py points OPSAGENT_DB at `<name>_test` before anything runs."""

import os

import pytest

DB = os.environ.get("OPSAGENT_DB")
pytestmark = pytest.mark.skipif(not DB, reason="needs OPSAGENT_DB (Postgres)")


def dbname(conninfo: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    return conninfo_to_dict(conninfo)["dbname"]


def test_the_tests_use_a_test_database():
    assert dbname(DB).endswith("_test")

def test_the_test_database_exists_and_answers():
    import psycopg

    with psycopg.connect(DB) as c:
        assert c.execute("SELECT current_database()").fetchone()[0] == dbname(DB)


def test_switching_twice_changes_nothing():
    from conftest import sibling_test_database

    assert sibling_test_database(DB) == DB, "an already-switched string isn't switched again (no _test_test)"
