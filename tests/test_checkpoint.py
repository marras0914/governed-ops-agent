"""Durable runs against a real Postgres (OPSAGENT_DB). Skipped without one; on the staging box:

    docker compose run --rm agent pytest

The resume test kills a real process mid-run (os._exit, no cleanup) and resumes it in a new process.
"""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from opsagent.checkpoint import DURABILITY, config, postgres_saver
from opsagent.graph import build_graph
from opsagent.state import Incident, TriageState
from opsagent.tools.docker_read import FixtureReader

DB = os.environ.get("OPSAGENT_DB")
pytestmark = pytest.mark.skipif(not DB, reason="needs OPSAGENT_DB (Postgres)")
FIX = Path(__file__).parent / "fixtures" / "deploy_missing_module.json"


def cli(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TELEGRAM_", "CORDON_"))}  # tests never message a real chat
    return subprocess.run([sys.executable, "-m", "opsagent", *args], capture_output=True, text=True, env=env, timeout=120)


def fresh_start():
    return "test-" + uuid.uuid4().hex[:10]  # a new incident start time each run, so threads never collide


def test_every_step_is_checkpointed():
    data = json.loads(FIX.read_text())
    incident = Incident.model_validate({**data["incident"], "started": fresh_start()})
    with postgres_saver(DB) as cp:
        g = build_graph(FixtureReader(data), checkpointer=cp)
        cfg = config(incident.thread_id)
        g.invoke(TriageState(incident=incident), cfg, durability=DURABILITY)
        snap = g.get_state(cfg)
        out = TriageState.model_validate(snap.values)
        assert out.path == ["gather", "classify", "explain", "decide"]
        assert out.proposal.action.value == "rollback"
        assert snap.next == ("approve",), "a rollback waits for a person"
        steps = list(g.get_state_history(cfg))
        assert len(steps) >= 5, "input plus one checkpoint per step"


def test_killed_mid_run_resumes_without_redoing_finished_steps():
    started = fresh_start()
    thread = f"triage/family-app/{started}"
    died = cli("triage", "--fixture", str(FIX), "--no-model", "--started", started, "--crash-at", "explain")
    assert died.returncode == 9, died.stderr  # killed as 'explain' started: nothing printed, nothing cleaned up

    with postgres_saver(DB) as cp:
        g = build_graph(FixtureReader(json.loads(FIX.read_text())), checkpointer=cp)
        saved = g.get_state(config(thread))
        assert saved.next == ("explain",), "the run stopped right where it was killed"
        assert saved.values["path"] == ["gather", "classify"]

    back = cli("resume", "--fixture", str(FIX), "--no-model", "--thread", thread)
    assert back.returncode == 0, back.stderr
    out = json.loads(back.stdout)
    assert out["path"] == ["gather", "classify", "explain", "decide"], "gather and classify ran once, not again"
    assert out["proposal"] == "rollback"
    assert out["status"] == "waiting for approval"


def test_the_same_incident_is_one_run():
    started = fresh_start()
    first = json.loads(cli("triage", "--fixture", str(FIX), "--no-model", "--started", started).stdout)
    again = json.loads(cli("triage", "--fixture", str(FIX), "--no-model", "--started", started).stdout)
    assert again == first, "a finished incident returns its saved result instead of running twice"
    assert again["path"] == ["gather", "classify", "explain", "decide"]
