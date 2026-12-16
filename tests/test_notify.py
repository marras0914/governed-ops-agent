"""Which chat channel is used, what a channel must do, and the request table's move to text ids."""

import os
import uuid
from datetime import datetime

import pytest

from opsagent import notify
from opsagent.notify.requests import MemoryStore, key_for
from opsagent.notify.telegram import Telegram


def test_unset_means_telegram_when_it_is_set_up_else_none(monkeypatch):
    assert notify.channel() == "none" and notify.from_env() is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    assert notify.channel() == "telegram"
    assert notify.from_env() is None, "setup mode (no chat id) can't send anything yet"
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    assert isinstance(notify.from_env(), Telegram)


def test_none_turns_telegram_off_even_with_a_token(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    monkeypatch.setenv("OPSAGENT_NOTIFY", "none")
    assert notify.from_env() is None


def test_a_misspelled_channel_is_an_error_not_silence(monkeypatch):
    monkeypatch.setenv("OPSAGENT_NOTIFY", "telegarm")
    with pytest.raises(ValueError, match="telegarm"):
        notify.from_env()


def test_a_misspelled_channel_stops_a_run_from_claiming_it_told_anyone(monkeypatch):
    from opsagent import runs

    monkeypatch.setenv("OPSAGENT_NOTIFY", "teams-typo")
    with pytest.raises(ValueError):
        runs.notify({"status": "waiting for approval"}, None, None)


def test_telegram_reports_are_plain_messages_to_the_chat():
    calls = []
    tg = Telegram("TOKEN", chat_id=555, allowed={1}, http=lambda m, p: calls.append((m, p)) or {"message_id": 1})
    tg.report("leo: app (crash loop)\n\n<not html>")
    assert calls == [("sendMessage", {"chat_id": 555, "text": "leo: app (crash loop)\n\n<not html>"})]


def test_the_store_keeps_ids_as_text_and_the_channel():
    store = MemoryStore()
    store.add("k", "triage/x/1", 555, 42, channel="telegram")
    row = store.get("k")
    assert row.pop("created_at") is not None  # the Teams bot refuses taps on old requests
    assert row == {"thread": "triage/x/1", "chat_id": "555", "message_id": "42", "channel": "telegram", "status": "waiting"}


def test_a_tap_on_a_request_with_angle_brackets_still_edits_cleanly():
    calls = []
    tg = Telegram("TOKEN", chat_id=555, allowed={1}, http=lambda m, p: calls.append((m, p)) or {"message_id": 42})
    store = MemoryStore()
    req = {"thread": "triage/a/1", "container": "a", "category": "crash_loop", "evidence": ["x"],
           "explanation": "e", "action": "restart", "reason": "r"}
    tg.ask(req, store)
    tap = {"callback_query": {"id": "c", "from": {"id": 1, "username": "m"}, "data": f"ok|{key_for('triage/a/1')}",
                              "message": {"text": "Restart a? It said <probably not copied>"}}}
    tg.handle(tap, store, lambda t, a: "done & dusted")
    edit = next(p for m, p in calls if m == "editMessageText")
    assert edit["chat_id"] == 555 and edit["message_id"] == 42, "Telegram gets its integer ids back"
    assert "&lt;probably not copied&gt;" in edit["text"] and "done &amp; dusted" in edit["text"]


def test_an_old_table_with_bigint_ids_is_migrated_in_place():
    dsn = os.environ.get("OPSAGENT_DB")
    if not dsn:
        pytest.skip("needs Postgres (OPSAGENT_DB)")
    import psycopg

    from opsagent.notify.requests import PostgresStore

    schema = "t_" + uuid.uuid4().hex[:8]  # its own schema: the real table is never touched
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
        try:
            c.execute(f"""CREATE TABLE {schema}.opsagent_approval_requests (key text PRIMARY KEY,
                thread text NOT NULL UNIQUE, chat_id bigint NOT NULL, message_id bigint NOT NULL,
                status text NOT NULL DEFAULT 'waiting', created_at timestamptz NOT NULL DEFAULT now(), answered_at timestamptz)""")
            c.execute(f"INSERT INTO {schema}.opsagent_approval_requests (key, thread, chat_id, message_id) "
                      "VALUES ('old', 'triage/old/1', 555, 42)")
            sep = "&" if "?" in dsn else "?"
            store = PostgresStore(f"{dsn}{sep}options=-csearch_path%3D{schema}")
            old = store.get("old")
            assert isinstance(old.pop("created_at"), datetime)  # kept through the migration: old requests can expire
            assert old == {"thread": "triage/old/1", "chat_id": "555", "message_id": "42",
                           "channel": "telegram", "status": "waiting"}
            store.add("new", "triage/new/1", "19:abc@thread.v2", "1712345678901", channel="teams")
            assert store.get("new")["chat_id"] == "19:abc@thread.v2"
            PostgresStore(f"{dsn}{sep}options=-csearch_path%3D{schema}")  # a second start changes nothing
            assert store.close("old", "approve") and not store.close("old", "reject")
        finally:
            c.execute(f"DROP SCHEMA {schema} CASCADE")
