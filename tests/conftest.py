"""Tests never send traces or chat messages, and don't pick up a box's settings: a test that needs one sets its own
(fake) value."""

import os

import pytest

CLEARED = ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY", "OPSAGENT_NOTIFY", "OPSAGENT_REMOTE_HOST")


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    for name in [k for k in os.environ if k.startswith(("TELEGRAM_", "TEAMS_"))]:
        monkeypatch.delenv(name)
