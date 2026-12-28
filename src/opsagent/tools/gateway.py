"""The agent's only way to the lab: MCP tool calls through the Cordon gateway (CORDON_URL, CORDON_GATEWAY_TOKEN).

Every call has a time limit; a refusal from the gateway or the server, a transport failure and a timeout all raise
ToolError, which the graph routes to its recovery step instead of crashing the run.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import timedelta

import httpx

from ..state import ContainerFacts

READ_TIMEOUT = 20  # seconds
# A pm2 host's reads go over SSH and run pm2 and, on Windows, a scheduled-task query there: about 10 s, more when the
# host is busy. Longer than pm2-ops' own SSH limit (SSH_TIMEOUT, 40 s), so its error arrives rather than a bare timeout.
PM2_READ_TIMEOUT = 60
WRITE_TIMEOUT = 90  # a stop alone can take Docker's full stop timeout; a rollback also removes and starts a container
WRITE_TOOLS = {"restart_container", "rollback_container"}


def _innermost(e: BaseException) -> BaseException:
    """The MCP client raises from inside task groups; the first leaf exception is the one that explains it."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


class ToolError(RuntimeError):
    """A tool call that didn't succeed. `blocked` is True when the gateway refused it."""

    def __init__(self, tool: str, message: str):
        self.tool = tool
        self.blocked = message.startswith("[cordon]")
        super().__init__(f"{tool}: {message}")


class Gateway:
    def __init__(self, url: str | None = None, token: str | None = None):
        self.url = url or os.environ.get("CORDON_URL", "http://127.0.0.1:7777/mcp")
        self.token = token or os.environ.get("CORDON_GATEWAY_TOKEN", "")

    @classmethod
    def from_env(cls) -> "Gateway | None":
        return cls() if os.environ.get("CORDON_URL") else None

    def call(self, tool: str, args: dict, timeout: float | None = None):
        if timeout is None:
            pm2 = os.environ.get("OPSAGENT_PM2_HOST", "").strip()
            timeout = (WRITE_TIMEOUT if tool in WRITE_TOOLS else PM2_READ_TIMEOUT if pm2 and tool.startswith(f"{pm2}_")
                       else READ_TIMEOUT)
        try:
            return asyncio.run(asyncio.wait_for(self._call(tool, args, timeout), timeout + 5))
        except Exception as group:  # connection refused, bad token, gateway down: all the same to the graph
            e = _innermost(group)
            if isinstance(e, ToolError):
                raise e from None
            if isinstance(e, TimeoutError) or "timed out" in str(e).lower():
                raise ToolError(tool, f"no answer within {timeout} seconds") from None
            raise ToolError(tool, f"couldn't reach the gateway ({type(e).__name__}: {e})") from None

    def list_tools(self) -> list[str]:
        return asyncio.run(self._list())

    @asynccontextmanager
    async def _session(self):
        """One MCP session per call: open, initialize, use, then end it (DELETE) so the gateway can let it go."""
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        auth = {"Authorization": f"Bearer {self.token}"}
        async with (
            create_mcp_http_client(headers=auth, timeout=httpx.Timeout(10, read=300)) as http,
            streamable_http_client(self.url, http_client=http) as (r, w, _),
            ClientSession(r, w) as s,
        ):
            await s.initialize()
            yield s

    async def _list(self) -> list[str]:
        async with self._session() as s:
            return [t.name for t in (await s.list_tools()).tools]

    async def _call(self, tool: str, args: dict, timeout: float):
        async with self._session() as s:
            res = await s.call_tool(tool, args, read_timeout_seconds=timedelta(seconds=timeout))
        text = "".join(getattr(c, "text", "") for c in res.content or [])
        if res.isError:
            raise ToolError(tool, text or "failed")
        if res.structuredContent is not None:
            sc = res.structuredContent
            return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
        try:
            return json.loads(text)
        except ValueError:
            return text


HOST_NAME = re.compile(r"^[a-z][a-z0-9]{0,15}$")  # deploy/cordon.config.js checks the same


def tool_prefix(host: str) -> str:
    """A read-only host's tools carry its name: leo -> leo_get_container (deploy/cordon.config.js)."""
    return f"{host}_" if host else ""


def remote_host(var: str = "OPSAGENT_REMOTE_HOST") -> str:
    """The read-only host this stack watches (OPSAGENT_REMOTE_HOST): a short name, which becomes its tools' prefix and
    part of its runs' threads. The address is elsewhere (REMOTE_SSH_HOST, the tunnel). pm2_host() is the same for a
    host that runs its apps with pm2."""
    name = os.environ.get(var, "").strip()
    if not name:
        raise SystemExit(f"Set {var} in .env: the short name of the read-only host to watch (e.g. prod3).")
    if not HOST_NAME.match(name):
        raise SystemExit(f"{var}={name!r}: use 1 to 16 lowercase letters and digits, starting with a letter.")
    return name


def pm2_host() -> str:
    """The read-only pm2 host this stack watches (OPSAGENT_PM2_HOST), named like remote_host(). docs/pm2-hosts.md."""
    name = remote_host("OPSAGENT_PM2_HOST")
    if name == os.environ.get("OPSAGENT_REMOTE_HOST", "").strip():
        raise SystemExit("OPSAGENT_PM2_HOST and OPSAGENT_REMOTE_HOST must be different names: each is its tools' prefix.")
    return name


def watched_hosts() -> list[str]:
    """Every read-only host this stack watches, Docker first: the names set in OPSAGENT_REMOTE_HOST and OPSAGENT_PM2_HOST."""
    hosts = []
    if os.environ.get("OPSAGENT_REMOTE_HOST", "").strip():
        hosts.append(remote_host())
    if os.environ.get("OPSAGENT_PM2_HOST", "").strip():
        hosts.append(pm2_host())
    return hosts


class GatewayReader:
    """ContainerReader through the gateway: get_container and get_logs, on the default engine or a named host."""

    def __init__(self, gw: Gateway, host: str = ""):
        self.gw, self.prefix = gw, tool_prefix(host)

    def list(self) -> list[dict]:
        return self.gw.call(f"{self.prefix}list_containers", {})

    def inspect(self, name: str) -> ContainerFacts:
        facts = self.gw.call(f"{self.prefix}get_container", {"name": name})
        if facts.get("exists") is False or facts.get("logs_before_start"):  # nothing in the logs about now
            return ContainerFacts.model_validate(facts)
        return ContainerFacts.model_validate({**facts, "logs": self.gw.call(f"{self.prefix}get_logs", {"name": name, "lines": 50})})


class GatewayWriter:
    """Carries out an approved action through the gateway, with the run's idempotency key."""

    TOOLS = {"restart": "restart_container", "rollback": "rollback_container"}

    def __init__(self, gw: Gateway):
        self.gw = gw

    def __call__(self, action: str, container: str, key: str) -> dict:
        return self.gw.call(self.TOOLS[action], {"name": container, "idempotency_key": key})
