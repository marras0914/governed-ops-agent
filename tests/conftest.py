"""Tests never send traces: a test that exercises tracing sets its own (fake) key."""

import pytest


@pytest.fixture(autouse=True)
def no_langsmith(monkeypatch):
    for name in ("LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        monkeypatch.delenv(name, raising=False)
