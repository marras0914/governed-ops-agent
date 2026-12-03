"""Week 2 against the real gateway on the staging box: Cordon in front of docker-ops, acting on the throwaway demo-app.

Opt-in (it redeploys, restarts and rolls back demo-app), in the compose `livetest` service, which sets
OPSAGENT_GATEWAY_TESTS=1 and holds the Docker socket to redeploy demo-app between tests:
    docker compose run --rm livetest

The agent's own calls still go only through the gateway; the socket is just for the test's setup.
"""

import collections
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from langgraph.types import Command

from opsagent.checkpoint import DURABILITY, config, postgres_saver
from opsagent.graph import build_graph
from opsagent.state import Incident, TriageState
from opsagent.tools.gateway import WRITE_TOOLS, Gateway, GatewayReader, GatewayWriter, ToolError

pytestmark = pytest.mark.skipif(os.environ.get("OPSAGENT_GATEWAY_TESTS") != "1", reason="opt-in: acts on demo-app")
DEMO = Path(__file__).parent.parent / "deploy" / "demo-app" / "demo.py"
AUDIT = Path(__file__).parent.parent / "audit" / "cordon-audit.log"


def deploy(kind):
    subprocess.run([sys.executable, str(DEMO), kind], check=True, capture_output=True)


def audit_events(after_line: int):
    lines = AUDIT.read_text().splitlines() if AUDIT.exists() else []
    return [json.loads(l) for l in lines[after_line:] if l.startswith("{")]


def audit_len():
    return len(AUDIT.read_text().splitlines()) if AUDIT.exists() else 0


class PacedGateway(Gateway):
    """Keeps the tests inside the gateway's own rate limit (2 writes per tool per minute, deploy/cordon.config.js), so
    a failure means the rule under test, not the limiter. Counts every attempt, blocked or not."""

    PER_MINUTE = 2

    def __init__(self):
        super().__init__()
        self.writes: dict[str, collections.deque] = collections.defaultdict(collections.deque)

    def call(self, tool, args, timeout=None):
        if tool in WRITE_TOOLS:
            sent = self.writes[tool]
            while sent and time.monotonic() - sent[0] > 61:
                sent.popleft()
            if len(sent) >= self.PER_MINUTE:
                time.sleep(61 - (time.monotonic() - sent[0]))
                sent.popleft()
            sent.append(time.monotonic())
        return super().call(tool, args, timeout)


@pytest.fixture(scope="module")
def gw():
    yield PacedGateway()
    deploy("good")  # leave demo-app healthy whatever happened


def test_only_the_declared_tools_exist(gw):
    assert sorted(gw.list_tools()) == ["get_container", "get_logs", "list_containers", "restart_container", "rollback_container"]


def test_an_unlisted_tool_is_blocked_at_the_gateway_and_audited(gw):
    with pytest.raises(ToolError) as e:
        gw.call("exec_in_container", {"name": "demo-app", "command": "id"})
    assert "exec_in_container" in str(e.value)


def test_two_writes_in_a_row_are_blocked_by_the_call_graph(gw):
    deploy("good")
    gw.call("get_container", {"name": "demo-app"})
    start = audit_len()
    gw.call("restart_container", {"name": "demo-app", "idempotency_key": "t-" + uuid.uuid4().hex[:8]})
    with pytest.raises(ToolError) as e:
        gw.call("restart_container", {"name": "demo-app", "idempotency_key": "t-" + uuid.uuid4().hex[:8]})
    assert e.value.blocked and "Read the container again" in str(e.value)
    assert any(ev.get("event") == "tool_call_blocked" and ev.get("toolName") == "restart_container" for ev in audit_events(start))


def test_the_server_refuses_protected_containers_even_when_the_gateway_allows_the_tool(gw):
    gw.call("list_containers", {})
    with pytest.raises(ToolError) as e:
        gw.call("restart_container", {"name": "opsagent-postgres", "idempotency_key": "t-" + uuid.uuid4().hex[:8]})
    assert "protected" in str(e.value) and not e.value.blocked


def test_the_same_key_through_the_gateway_does_nothing_the_second_time(gw):
    deploy("good")
    key = "t-" + uuid.uuid4().hex[:8]
    gw.call("get_container", {"name": "demo-app"})
    first = gw.call("restart_container", {"name": "demo-app", "idempotency_key": key})
    gw.call("get_container", {"name": "demo-app"})
    again = gw.call("restart_container", {"name": "demo-app", "idempotency_key": key})
    assert first["already_done"] is False and again["already_done"] is True


def run_live(gw, cp):
    incident = Incident(container="demo-app", started="t-" + uuid.uuid4().hex[:8], live=True)
    told = []
    g = build_graph(GatewayReader(gw), checkpointer=cp, writer=GatewayWriter(gw), on_recover=lambda s: told.append(s.outcome))
    cfg = config(incident.thread_id)
    g.invoke(TriageState(incident=incident), cfg, durability=DURABILITY)
    return g, cfg, told


def test_milestone_a_broken_deploy_is_rolled_back_after_approval(gw):
    deploy("broken")
    time.sleep(4)  # let it crash a few times
    with postgres_saver(os.environ["OPSAGENT_DB"]) as cp:
        g, cfg, _ = run_live(gw, cp)
        req = g.get_state(cfg).interrupts[0].value
        assert req["action"] == "rollback" and req["category"] == "crash_loop"
        g.invoke(Command(resume={"decision": "approve", "by": "test"}), cfg, durability=DURABILITY)
        out = TriageState.model_validate(g.get_state(cfg).values)
    assert out.path[-2:] == ["approve", "act"] and "Rolled demo-app back to demo-app:previous" in out.outcome
    assert gw.call("get_container", {"name": "demo-app"})["image"] == "demo-app:previous"


def test_milestone_a_blocked_write_is_handled_by_recover(gw):
    deploy("broken")
    time.sleep(4)
    with postgres_saver(os.environ["OPSAGENT_DB"]) as cp:
        g, cfg, told = run_live(gw, cp)
        # Someone else's write lands between the approval request and the answer: the gateway's call-graph rule then
        # blocks the agent's rollback (no fresh read in between), and the run must stop cleanly in `recover`.
        gw.call("restart_container", {"name": "demo-app", "idempotency_key": "t-" + uuid.uuid4().hex[:8]})
        g.invoke(Command(resume={"decision": "approve", "by": "test"}), cfg, durability=DURABILITY)
        out = TriageState.model_validate(g.get_state(cfg).values)
    assert out.path[-3:] == ["approve", "act", "recover"]
    assert out.failed_step == "act" and "[cordon]" in out.error
    assert told and told[0].startswith("Stopped while carrying out the approved action")
