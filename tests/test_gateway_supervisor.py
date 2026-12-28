"""The gateway's entrypoint (src/opsagent/gateway_supervisor.py), with a small Python child standing in for Cordon."""

import io
import sys
import time

from opsagent.gateway_supervisor import supervise


def child(*lines: str, then: str = "") -> list[str]:
    """A stand-in for Cordon: prints the lines, then runs `then` (e.g. a long sleep, or an exit code)."""
    body = "".join(f"print({line!r}, flush=True)\n" for line in lines) + then
    return [sys.executable, "-c", "import sys, time\n" + body]


def test_output_passes_through_and_the_exit_code_is_cordons():
    out = io.StringIO()
    assert supervise(child("[cordon] listening on 7777", then="sys.exit(3)"), out=out, settle=0) == 3
    assert out.getvalue() == "[cordon] listening on 7777\n"


def test_a_lost_tool_server_stops_cordon_so_docker_restarts_the_gateway():
    out = io.StringIO()
    start = time.monotonic()
    code = supervise(child("[cordon] warn: upstream 'jobs' disconnected", then="time.sleep(60)"), out=out, settle=0)
    assert code == 1
    assert time.monotonic() - start < 30, "Cordon was stopped, not waited out"
    assert "tool server 'jobs' stopped and Cordon won't restart it" in out.getvalue()


def test_one_lost_during_start_up_does_not_loop_the_gateway():
    out = io.StringIO()
    code = supervise(child("[cordon] warn: upstream 'jobs' disconnected", "[cordon] still serving", then="sys.exit(0)"),
                     out=out, settle=300)
    assert code == 0, "it kept running"
    assert "stopped during start-up; not restarting" in out.getvalue()
    assert out.getvalue().endswith("[cordon] still serving\n")
