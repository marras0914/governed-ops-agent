"""The HTTP API: auth, input checks, the event stream, and (with Postgres) pause, approve once, look up."""

import json
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from opsagent import runs
from opsagent.api import create_app

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def events(resp) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in resp.text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def client(monkeypatch):
    for k in list(os.environ):
        if k.startswith(("TELEGRAM_", "CORDON_")):
            monkeypatch.delenv(k)
    return TestClient(create_app(TOKEN))


@pytest.fixture
def no_db(monkeypatch):
    monkeypatch.setattr(runs, "dsn", lambda: None)


def test_health_needs_no_token(client):
    assert client.get("/health").json() == {"ok": True}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}])
def test_everything_else_needs_the_token(client, headers):
    assert client.post("/runs", json={"fixture": "healthy"}, headers=headers).status_code == 401
    assert client.get("/runs/triage/x/y", headers=headers).status_code == 401


def test_a_short_token_is_refused():
    with pytest.raises(ValueError):
        create_app("short")


@pytest.mark.parametrize(("body", "status"), [
    ({"fixture": "healthy", "container": "x"}, 422),
    ({}, 422),
    ({"fixture": "../../etc/passwd"}, 422),
    ({"container": "x; rm -rf /"}, 422),
    ({"fixture": "no_such_fixture"}, 404),
    ({"container": "demo-app"}, 503),  # no gateway configured: never falls back to a direct Docker connection
])
def test_bad_requests_are_refused(client, no_db, body, status):
    assert client.post("/runs", json=body, headers=AUTH).status_code == status


def test_a_run_streams_its_steps_then_the_result(client, no_db):
    r = client.post("/runs", json={"fixture": "deploy_missing_module", "model": False}, headers=AUTH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    ev = events(r)
    assert [e["node"] for e in ev if e["type"] == "step"] == ["gather", "classify", "explain", "decide"]
    assert ev[1]["detail"]["category"] == "crash_loop"
    assert ev[-1]["type"] == "done" and ev[-1]["summary"]["proposal"] == "rollback"


needs_db = pytest.mark.skipif(not os.environ.get("OPSAGENT_DB"), reason="needs Postgres (OPSAGENT_DB)")


@needs_db
def test_pause_approve_once_and_look_up(client):
    started = "api-" + uuid.uuid4().hex[:8]
    ev = events(client.post("/runs", json={"fixture": "deploy_missing_module", "model": False, "started": started}, headers=AUTH))
    paused = next(e for e in ev if e["type"] == "paused")
    thread = paused["thread"]
    assert paused["request"]["action"] == "rollback" and ev[-1]["summary"]["status"] == "waiting for approval"

    done = events(client.post(f"/runs/{thread}/approval", json={"decision": "approve", "by": "api-test"}, headers=AUTH))
    assert [e["node"] for e in done if e["type"] == "step"] == ["approve", "act"]
    assert done[-1]["summary"]["approval"]["by"] == "api-test"

    again = client.post(f"/runs/{thread}/approval", json={"decision": "reject", "by": "someone"}, headers=AUTH)
    assert again.status_code == 409
    assert client.get(f"/runs/{thread}", headers=AUTH).json()["path"][-2:] == ["approve", "act"]


@needs_db
def test_two_channels_answering_at_once_resume_the_run_once(client):
    started = "race-" + uuid.uuid4().hex[:8]
    ev = events(client.post("/runs", json={"fixture": "hung_unhealthy", "model": False, "started": started}, headers=AUTH))
    thread = ev[-1]["thread"]
    from opsagent.state import Approval

    first = runs.begin_answer(thread, Approval(decision="reject", by="telegram"))  # claimed, not yet run
    second = client.post(f"/runs/{thread}/approval", json={"decision": "approve", "by": "api"}, headers=AUTH)
    assert second.status_code == 409
    assert list(first)[-1].summary["outcome"].startswith("Rejected by telegram")


def test_unknown_run_is_404(client):
    if not os.environ.get("OPSAGENT_DB"):
        pytest.skip("needs Postgres (OPSAGENT_DB)")
    assert client.get("/runs/triage/nothing/here", headers=AUTH).status_code == 404
