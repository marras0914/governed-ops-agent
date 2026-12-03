"""The rules on their own: classification order, signatures, recent change, protection and the policy table."""

from datetime import UTC, datetime, timedelta

import pytest

from opsagent.rules import Policy, classify, decide, is_protected, match_signatures
from opsagent.state import Action, Category, ContainerFacts, Incident

NOW = datetime(2026, 11, 25, 18, 0, tzinfo=UTC)


def facts(**kw):
    return ContainerFacts(observed_at=NOW, created_at=NOW - timedelta(days=10), **kw)


@pytest.mark.parametrize("kw,cat", [
    (dict(exists=False), Category.MISSING),
    (dict(status="restarting", exit_code=137, oom_killed=True), Category.OUT_OF_MEMORY),  # memory beats crash loop
    (dict(status="running", restart_count=3), Category.CRASH_LOOP),
    (dict(status="running", health="unhealthy"), Category.UNHEALTHY),
    (dict(status="exited", exit_code=2), Category.EXITED_ERROR),
    (dict(status="exited", exit_code=0), Category.UNKNOWN),  # stopped on purpose? not the agent's call
    (dict(status="running", health="none"), Category.HEALTHY),
    (dict(status="running", health="starting"), Category.UNKNOWN),
])
def test_classify_order(kw, cat):
    assert classify(facts(**kw)).category is cat


def test_signatures_found_once_in_order():
    assert match_signatures(["Error: Cannot find module 'x'", "listen EADDRINUSE :::8788", "Cannot find module 'y'"]) == ["missing_module", "port_in_use"]
    assert match_signatures(["all good"]) == []


def test_recent_change_uses_the_window():
    f = ContainerFacts(status="restarting", observed_at=NOW, created_at=NOW - timedelta(hours=23))
    assert classify(f).recent_change
    assert not classify(f, Policy(recent_hours=12)).recent_change
    assert "recreated 23 hours ago" in classify(f).evidence


def test_protection_patterns():
    assert is_protected("app-postgres") and is_protected("Redis") and is_protected("hub-db")
    assert not is_protected("family-app") and not is_protected("kb-web")


def dx(**kw):
    f = facts(**{k: v for k, v in kw.items() if k != "logs"}, logs=kw.get("logs", []))
    return classify(f), f


@pytest.mark.parametrize("container,kw,action", [
    ("app", dict(status="running", health="healthy"), Action.NONE),
    ("app", dict(status="running", health="unhealthy"), Action.RESTART),
    ("app-postgres", dict(status="running", health="unhealthy"), Action.ESCALATE),
    ("app", dict(status="exited", exit_code=1, logs=["SyntaxError: Unexpected token"]), Action.ESCALATE),  # code, no change
    ("app", dict(status="exited", exit_code=1, logs=["listen EADDRINUSE"]), Action.ESCALATE),
    ("app", dict(status="exited", exit_code=1), Action.RESTART),
    ("app", dict(status="restarting", restart_count=9), Action.ESCALATE),  # crash loop without a change
])
def test_decide_table(container, kw, action):
    d, f = dx(**kw)
    assert decide(Incident(container=container), d, f).action is action


def test_rollback_needs_a_recent_change_and_a_previous_image():
    f = ContainerFacts(status="restarting", restart_count=4, observed_at=NOW, created_at=NOW - timedelta(minutes=5),
                       logs=["Error: no such column: counted"], previous_image="app:previous")
    assert decide(Incident(container="app"), classify(f), f).action is Action.ROLLBACK
    f2 = f.model_copy(update={"previous_image": None})
    assert decide(Incident(container="app"), classify(f2), f2).action is Action.ESCALATE
    f3 = f.model_copy(update={"created_at": NOW - timedelta(days=3)})
    assert decide(Incident(container="app"), classify(f3), f3).action is Action.ESCALATE, "code error without a change"
