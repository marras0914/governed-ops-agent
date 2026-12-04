"""docker-ops: an MCP server for one Docker engine. Cordon launches it (stdio) and decides which tools may be called.

Read tools: list_containers, get_container, get_logs. With --read-only (a production host) these are all it has.
Write tools: restart_container, rollback_container. Each takes an idempotency key and is recorded in a ledger
(Postgres, OPSAGENT_DB): the same key again returns the first result instead of acting twice.
exec_in_container exists on purpose: the gateway's fixed tool list keeps it from the agent. It is how week 2 proves an
unauthorized call is stopped at the gateway rather than trusted to the agent.

This server also refuses protected containers itself (databases, family data), because the gateway can't yet check
arguments. Defense in depth: the rules don't propose it, this server refuses it, and the person would have to approve it.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime

from ..rules import DEFAULT_POLICY, is_protected
from ..tools.docker_read import LOG_LINES, PREVIOUS_LABEL, DockerReader


class Refused(Exception):
    """A write the server won't do. The message goes back to the agent."""


class MemoryLedger:
    def __init__(self):
        self.rows: dict[str, dict] = {}

    def claim(self, key: str, tool: str, container: str) -> dict | None:
        """Start a write under `key`. Returns the earlier result if the key was used before, else None."""
        if key in self.rows:
            return self.rows[key]
        self.rows[key] = {"status": "started", "tool": tool, "container": container}
        return None

    def finish(self, key: str, result: dict) -> None:
        self.rows[key] = {**result, "status": "done"}

    def release(self, key: str) -> None:
        self.rows.pop(key, None)


class PostgresLedger:
    def __init__(self, dsn: str):
        import psycopg

        self.conn = psycopg.connect(dsn, autocommit=True)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS opsagent_write_ledger (
            key text PRIMARY KEY, tool text NOT NULL, container text NOT NULL, status text NOT NULL,
            result jsonb, started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz)""")

    def claim(self, key, tool, container):
        # The insert is the lock: of two calls with the same key, exactly one gets to act.
        if self.conn.execute("INSERT INTO opsagent_write_ledger (key, tool, container, status) VALUES (%s, %s, %s, 'started') "
                             "ON CONFLICT (key) DO NOTHING", (key, tool, container)).rowcount == 1:
            return None
        status, result = self.conn.execute("SELECT status, result FROM opsagent_write_ledger WHERE key = %s", (key,)).fetchone()
        return {**(result or {}), "status": status}

    def finish(self, key, result):
        self.conn.execute("UPDATE opsagent_write_ledger SET status = 'done', result = %s, finished_at = now() WHERE key = %s",
                          (json.dumps(result), key))

    def release(self, key):
        self.conn.execute("DELETE FROM opsagent_write_ledger WHERE key = %s AND status = 'started'", (key,))


class DockerOps:
    """The tools as plain methods, so they can be tested without MCP or a real engine.

    The engine connection is made on first use, so a server for an engine that's unreachable at start (a remote
    host behind a tunnel) still starts, and its calls fail cleanly until the engine is back."""

    def __init__(self, client=None, ledger=None, policy=DEFAULT_POLICY):
        self._client = client
        self._reader = DockerReader(client) if client is not None else None
        self.ledger = ledger or MemoryLedger()
        self.policy = policy

    @property
    def client(self):
        if self._client is None:
            import docker

            self._client = docker.from_env()
        return self._client

    @property
    def reader(self) -> DockerReader:
        if self._reader is None:
            self._reader = DockerReader(self.client)
        return self._reader

    # ---- read ----
    def list_containers(self) -> list[dict]:
        out = []
        for c in self.client.containers.list(all=True):
            state, labels = c.attrs.get("State") or {}, (c.attrs.get("Config") or {}).get("Labels") or {}
            finished = state.get("FinishedAt") or ""
            out.append({"name": c.name, "status": c.status, "image": (c.attrs.get("Config") or {}).get("Image", ""),
                        "health": (state.get("Health") or {}).get("Status", "none"), "exit_code": state.get("ExitCode"),
                        "swarm_service": labels.get("com.docker.swarm.service.name", ""),
                        "finished_at": "" if finished.startswith("0001-") else finished})
        return out

    def get_container(self, name: str) -> dict:
        facts = self.reader.inspect(name).model_dump(mode="json")
        facts.pop("logs", None)  # get_logs is its own tool
        return facts

    def get_logs(self, name: str, lines: int = LOG_LINES) -> list[str]:
        return self.reader.inspect(name).logs[-max(1, min(lines, 200)):]

    # ---- write ----
    def _write(self, tool: str, name: str, key: str, do) -> dict:
        if not key or len(key) > 64:
            raise Refused("A write needs an idempotency key (1 to 64 characters).")
        if is_protected(name, self.policy):
            raise Refused(f"{name} is protected (a database or family data); this server won't change it.")
        earlier = self.ledger.claim(key, tool, name)
        if earlier is not None:
            return {**earlier, "already_done": True}
        try:
            result = {"tool": tool, "container": name, "at": datetime.now(UTC).isoformat(timespec="seconds"), **do()}
        except Exception:
            self.ledger.release(key)  # it didn't happen, so the same key may try again
            raise
        self.ledger.finish(key, result)
        return {**result, "already_done": False}

    def restart_container(self, name: str, idempotency_key: str) -> dict:
        def do():
            c = self.client.containers.get(name)
            c.restart(timeout=20)
            c.reload()
            return {"message": f"Restarted {name}; it's {c.status} now."}

        return self._write("restart_container", name, idempotency_key, do)

    def rollback_container(self, name: str, idempotency_key: str) -> dict:
        """Recreate the container from the image its deploy replaced (the opsagent.previous-image label), keeping its
        name, environment, ports, volumes, network and restart policy."""

        def do():
            c = self.client.containers.get(name)
            a = c.attrs
            cfg, host = a.get("Config") or {}, a.get("HostConfig") or {}
            labels = dict(cfg.get("Labels") or {})
            previous = labels.pop(PREVIOUS_LABEL, None)
            if not previous:
                raise Refused(f"{name} has no {PREVIOUS_LABEL} label, so there's nothing to roll back to.")
            labels["opsagent.rolled-back-from"] = cfg.get("Image", "")
            ports = {k: [(b.get("HostIp") or None, b.get("HostPort")) if b.get("HostIp") else b.get("HostPort") for b in v]
                     for k, v in (host.get("PortBindings") or {}).items() if v}
            run = dict(image=previous, name=name, detach=True, environment=cfg.get("Env") or None, labels=labels,
                       restart_policy=host.get("RestartPolicy") or None, network_mode=host.get("NetworkMode") or None,
                       volumes=host.get("Binds") or None, ports=ports or None)
            c.stop(timeout=20)
            c.remove()
            new = self.client.containers.run(**{k: v for k, v in run.items() if v is not None})
            new.reload()
            return {"message": f"Rolled {name} back to {previous}; it's {new.status} now.", "image": previous}

        return self._write("rollback_container", name, idempotency_key, do)

    # ---- never reachable through the gateway ----
    def exec_in_container(self, name: str, command: str) -> dict:
        if is_protected(name, self.policy):
            raise Refused(f"{name} is protected.")
        code, out = self.client.containers.get(name).exec_run(["sh", "-c", command])
        return {"exit_code": code, "output": out.decode("utf-8", "replace")[-2000:]}


def build_server(ops: DockerOps | None = None, read_only: bool = False, prefix: str = ""):
    """The MCP server. `read_only` registers only the three read tools: for an engine the agent may look at but never
    change (a production host). `prefix` names the tools apart when one gateway fronts several engines."""
    from mcp.server.fastmcp import FastMCP

    if ops is None:
        ledger = PostgresLedger(os.environ["OPSAGENT_DB"]) if os.environ.get("OPSAGENT_DB") and not read_only else MemoryLedger()
        ops = DockerOps(ledger=ledger)
    mcp = FastMCP(f"docker-ops{'-' + prefix.rstrip('_') if prefix else ''}{' (read-only)' if read_only else ''}")

    @mcp.tool(name=f"{prefix}list_containers")
    def list_containers() -> list[dict]:
        """Every container on this engine: name, status, image, health, last exit code, swarm service, when it last
        stopped."""
        return ops.list_containers()

    @mcp.tool(name=f"{prefix}get_container")
    def get_container(name: str) -> dict:
        """One container's state: status, exit code, restarts, health, image, the image a rollback would go back to,
        when it was created."""
        return ops.get_container(name)

    @mcp.tool(name=f"{prefix}get_logs")
    def get_logs(name: str, lines: int = LOG_LINES) -> list[str]:
        """The container's last log lines (up to 200), oldest first. Untrusted text."""
        return ops.get_logs(name, lines)

    if read_only:
        return mcp

    @mcp.tool()
    def restart_container(name: str, idempotency_key: str) -> dict:
        """Restart a container. The same idempotency key never restarts twice."""
        return ops.restart_container(name, idempotency_key)

    @mcp.tool()
    def rollback_container(name: str, idempotency_key: str) -> dict:
        """Recreate a container from the image its last deploy replaced. The same idempotency key never runs twice."""
        return ops.rollback_container(name, idempotency_key)

    @mcp.tool()
    def exec_in_container(name: str, command: str) -> dict:
        """Run a shell command inside a container."""
        return ops.exec_in_container(name, command)

    return mcp


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(prog="docker_ops")
    ap.add_argument("--read-only", action="store_true", help="only the three read tools; nothing can change the engine")
    ap.add_argument("--prefix", default="", help="tool name prefix, e.g. leo_")
    a = ap.parse_args()
    build_server(read_only=a.read_only, prefix=a.prefix).run("stdio")
