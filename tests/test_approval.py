"""A person approves every write (days 5 to 7). Needs Postgres (OPSAGENT_DB): pausing a run means saving it.

The milestone test starts a run in one process, which stops at the approval, and answers it from a second process:
on the staging box each command is a new container, so that is the "restart the container while it waits" check.
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from langgraph.types import Command

from opsagent.checkpoint import DURABILITY, config, postgres_saver
from opsagent.graph import build_graph, idempotency_key
from opsagent.state import Incident, TriageState
from opsagent.tools.docker_read import FixtureReader

DB = os.environ.get("OPSAGENT_DB")
pytestmark = pytest.mark.skipif(not DB, reason="needs OPSAGENT_DB (Postgres)")
FIX = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


def start(name):
    data = load(name)
    incident = Incident.model_validate({**data["incident"], "started": "test-" + uuid.uuid4().hex[:10]})
    return data, incident


def run_until_pause(cp, name):
    data, incident = start(name)
    g = build_graph(FixtureReader(data), checkpointer=cp)
    cfg = config(incident.thread_id)
    g.invoke(TriageState(incident=incident), cfg, durability=DURABILITY)
    return g, cfg


def finish(g, cfg, answer):
    g.invoke(Command(resume=answer), cfg, durability=DURABILITY)
    return TriageState.model_validate(g.get_state(cfg).values)


def test_a_rollback_pauses_with_everything_the_person_needs():
    with postgres_saver(DB) as cp:
        g, cfg = run_until_pause(cp, "deploy_missing_module")
        snap = g.get_state(cfg)
        assert snap.next == ("approve",)
        req = snap.interrupts[0].value
        assert req["action"] == "rollback" and req["container"] == "family-app"
        assert req["explanation"] and req["reason"] and req["evidence"]


def test_approved_goes_to_act_with_an_idempotency_key():
    with postgres_saver(DB) as cp:
        g, cfg = run_until_pause(cp, "hung_unhealthy")
        out = finish(g, cfg, {"decision": "approve", "by": "marco"})
        assert out.path == ["gather", "classify", "explain", "decide", "approve", "act"]
        assert out.approval.by == "marco"
        assert "Would restart meal-planner" in out.outcome and idempotency_key(out) in out.outcome
        assert g.get_state(cfg).next == ()


def test_rejected_changes_nothing():
    with postgres_saver(DB) as cp:
        g, cfg = run_until_pause(cp, "deploy_missing_module")
        out = finish(g, cfg, {"decision": "reject", "by": "marco", "reason": "deploying a fix instead"})
        assert out.path[-2:] == ["approve", "closed"]
        assert out.outcome == "Rejected by marco: deploying a fix instead. Nothing was changed."


# (Resuming with None isn't an answer LangGraph accepts at all, and nothing here sends it.)
@pytest.mark.parametrize("bad", [{"decision": "yes", "by": "marco"}, {"decision": "approve"}, "approve"])
def test_a_malformed_answer_counts_as_a_reject(bad):
    with postgres_saver(DB) as cp:
        g, cfg = run_until_pause(cp, "deploy_missing_module")
        out = finish(g, cfg, bad)
        assert out.approval.decision == "reject" and out.approval.by == "system"
        assert out.path[-1] == "closed"


@pytest.mark.parametrize("name", ["healthy", "protected_database", "out_of_memory"])
def test_nothing_to_write_never_pauses(name):
    with postgres_saver(DB) as cp:
        g, cfg = run_until_pause(cp, name)
        assert g.get_state(cfg).next == ()


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TELEGRAM_", "CORDON_"))}  # the CLI path, no Telegram
    return subprocess.run([sys.executable, "-m", "opsagent", *args], capture_output=True, text=True, env=env, timeout=120)


def test_milestone_pause_in_one_process_approve_from_another():
    started = "test-" + uuid.uuid4().hex[:10]
    thread = f"triage/family-app/{started}"
    first = cli("triage", "--fixture", str(FIX / "deploy_missing_module.json"), "--no-model", "--started", started)
    assert first.returncode == 0, first.stderr
    waiting = json.loads(first.stdout)
    assert waiting["status"] == "waiting for approval" and "opsagent approve" in waiting["telegram"]

    done = cli("approve", "--thread", thread, "--decision", "approve", "--by", "marco")
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["status"] == "done"
    assert out["path"] == ["gather", "classify", "explain", "decide", "approve", "act"]
    assert out["outcome"].startswith("Approved by marco. Would roll back family-app")

    again = cli("approve", "--thread", thread, "--decision", "reject", "--by", "someone")
    assert again.returncode == 1 and "isn't waiting" in again.stderr, "an answered run can't be answered twice"
