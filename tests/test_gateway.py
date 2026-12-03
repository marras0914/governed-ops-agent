"""The gateway client's contract with the graph: every failure is a ToolError that says what went wrong."""

import socket

import pytest

from opsagent.tools.gateway import READ_TIMEOUT, WRITE_TIMEOUT, Gateway, ToolError


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_an_unreachable_gateway_is_a_tool_error_naming_the_real_cause():
    gw = Gateway(url=f"http://127.0.0.1:{closed_port()}/mcp", token="t")
    with pytest.raises(ToolError) as e:
        gw.call("get_container", {"name": "demo-app"})
    assert "couldn't reach the gateway" in str(e.value) and "ExceptionGroup" not in str(e.value)
    assert not e.value.blocked


@pytest.mark.parametrize(("tool", "budget"), [("get_container", READ_TIMEOUT), ("restart_container", WRITE_TIMEOUT),
                                              ("rollback_container", WRITE_TIMEOUT)])
def test_writes_get_the_longer_time_budget_by_default(monkeypatch, tool, budget):
    seen = []

    async def fake_call(self, tool, args, timeout):
        seen.append(timeout)
        return {}

    monkeypatch.setattr(Gateway, "_call", fake_call)
    Gateway(url="http://unused/mcp", token="t").call(tool, {})
    assert seen == [budget]


def test_a_slow_answer_is_reported_as_a_timeout(monkeypatch):
    async def slow(self, tool, args, timeout):
        raise ExceptionGroup("unhandled errors in a TaskGroup", [TimeoutError()])

    monkeypatch.setattr(Gateway, "_call", slow)
    with pytest.raises(ToolError, match="no answer within 20 seconds"):
        Gateway(url="http://unused/mcp", token="t").call("get_logs", {})
