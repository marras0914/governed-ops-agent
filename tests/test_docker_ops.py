"""The docker-ops MCP server: its tools against a stand-in Docker engine, and over a real MCP session in memory."""

import asyncio
import json

import pytest

from opsagent.mcp_server.docker_ops import DockerOps, MemoryLedger, Refused, build_server


class FakeContainer:
    def __init__(self, name, image="demo-app:broken", labels=None, status="restarting"):
        self.name, self.status = name, status
        self.attrs = {
            "Created": "2026-12-03T17:00:00Z", "RestartCount": 5,
            "State": {"Status": status, "ExitCode": 1, "OOMKilled": False},
            "Config": {"Image": image, "Env": ["A=1"], "Labels": dict(labels or {})},
            "HostConfig": {"RestartPolicy": {"Name": "always"}, "NetworkMode": "bridge", "Binds": ["/data:/data"],
                           "PortBindings": {"80/tcp": [{"HostIp": "", "HostPort": "8081"}]}},
        }
        self.calls = []

    def logs(self, tail, timestamps):
        return b"Error: Cannot find module '/app/server.js'\n"

    def restart(self, timeout):
        self.calls.append("restart")

    def reload(self):
        pass

    def stop(self, timeout):
        self.calls.append("stop")

    def remove(self):
        self.calls.append("remove")

    def exec_run(self, cmd):
        self.calls.append(("exec", cmd))
        return 0, b"ok"


class FakeEngine:
    def __init__(self, *containers):
        self.by = {c.name: c for c in containers}
        self.containers = self
        self.ran = []

    def get(self, name):
        if name not in self.by:
            from docker.errors import NotFound

            raise NotFound("no such container")
        return self.by[name]

    def list(self, all):
        return list(self.by.values())

    def run(self, **kw):
        self.ran.append(kw)
        new = FakeContainer(kw["name"], image=kw["image"], labels=kw.get("labels"), status="running")
        self.by[kw["name"]] = new
        return new


def ops(*containers):
    eng = FakeEngine(*containers)
    return DockerOps(client=eng, ledger=MemoryLedger()), eng


def test_reads():
    o, _ = ops(FakeContainer("demo-app", labels={"opsagent.previous-image": "demo-app:previous"}))
    assert o.list_containers() == [{"name": "demo-app", "status": "restarting", "image": "demo-app:broken",
                                    "health": "none", "exit_code": 1, "swarm_service": "", "finished_at": ""}]
    g = o.get_container("demo-app")
    assert g["previous_image"] == "demo-app:previous" and g["restart_count"] == 5 and "logs" not in g
    assert o.get_logs("demo-app", lines=999) == ["Error: Cannot find module '/app/server.js'"]
    assert o.get_container("gone")["exists"] is False


def test_the_same_key_never_writes_twice():
    c = FakeContainer("demo-app")
    o, _ = ops(c)
    first = o.restart_container("demo-app", "k1")
    again = o.restart_container("demo-app", "k1")
    assert c.calls == ["restart"], "restarted once"
    assert first["already_done"] is False and again["already_done"] is True
    assert again["message"] == first["message"]
    o.restart_container("demo-app", "k2")
    assert c.calls == ["restart", "restart"], "a new key is a new action"


def test_a_failed_write_can_be_retried_with_the_same_key():
    c = FakeContainer("demo-app")
    o, _ = ops(c)

    def boom(timeout):
        raise RuntimeError("engine hiccup")

    c.restart = boom
    with pytest.raises(RuntimeError):
        o.restart_container("demo-app", "k1")
    c.restart = lambda timeout: c.calls.append("restart")
    assert o.restart_container("demo-app", "k1")["already_done"] is False


def test_protected_and_bad_keys_are_refused_by_the_server_itself():
    o, _ = ops(FakeContainer("app-postgres"), FakeContainer("demo-app"))
    with pytest.raises(Refused, match="protected"):
        o.restart_container("app-postgres", "k")
    with pytest.raises(Refused, match="protected"):
        o.exec_in_container("app-postgres", "psql")
    with pytest.raises(Refused, match="idempotency key"):
        o.restart_container("demo-app", "")


def test_rollback_recreates_from_the_previous_image_keeping_the_setup():
    c = FakeContainer("demo-app", labels={"opsagent.previous-image": "demo-app:previous", "team": "home"})
    o, eng = ops(c)
    r = o.rollback_container("demo-app", "k1")
    assert c.calls == ["stop", "remove"]
    run = eng.ran[0]
    assert run["image"] == "demo-app:previous" and run["name"] == "demo-app"
    assert run["environment"] == ["A=1"] and run["volumes"] == ["/data:/data"] and run["ports"] == {"80/tcp": ["8081"]}
    assert run["restart_policy"] == {"Name": "always"}
    assert run["labels"] == {"team": "home", "opsagent.rolled-back-from": "demo-app:broken"}
    assert "Rolled demo-app back to demo-app:previous" in r["message"]
    assert o.rollback_container("demo-app", "k1")["already_done"] is True and len(eng.ran) == 1


def test_rollback_without_a_previous_image_is_refused():
    o, eng = ops(FakeContainer("demo-app"))
    with pytest.raises(Refused, match="nothing to roll back"):
        o.rollback_container("demo-app", "k1")
    assert eng.ran == []


def test_over_mcp_tools_are_listed_and_refusals_come_back_as_errors():
    from mcp.shared.memory import create_connected_server_and_client_session

    o, _ = ops(FakeContainer("demo-app"), FakeContainer("app-postgres"))
    server = build_server(o)

    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as s:
            names = sorted(t.name for t in (await s.list_tools()).tools)
            ok = await s.call_tool("restart_container", {"name": "demo-app", "idempotency_key": "x1"})
            no = await s.call_tool("restart_container", {"name": "app-postgres", "idempotency_key": "x2"})
            return names, ok, no

    names, ok, no = asyncio.run(go())
    assert names == ["exec_in_container", "get_container", "get_logs", "list_containers", "restart_container", "rollback_container"]
    body = ok.structuredContent or json.loads(ok.content[0].text)  # plain dicts come back as JSON text
    assert not ok.isError and body["already_done"] is False
    assert no.isError and "protected" in no.content[0].text


def test_a_read_only_server_has_only_the_prefixed_read_tools_and_cannot_write():
    from mcp.shared.memory import create_connected_server_and_client_session

    c = FakeContainer("family-hub", labels={"opsagent.previous-image": "family-hub:previous"})
    o, eng = ops(c)
    server = build_server(o, read_only=True, prefix="leo_")

    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as s:
            names = sorted(t.name for t in (await s.list_tools()).tools)
            listed = await s.call_tool("leo_list_containers", {})
            tries = [await s.call_tool(t, {"name": "family-hub", "idempotency_key": "x"})
                     for t in ("restart_container", "leo_restart_container", "rollback_container")]
            return names, listed, tries

    names, listed, tries = asyncio.run(go())
    assert names == ["leo_get_container", "leo_get_logs", "leo_list_containers"]
    assert not listed.isError
    assert all(t.isError for t in tries), "no write tool exists to call"
    assert c.calls == [] and eng.ran == [], "nothing on the engine changed"


def test_swarm_service_and_finish_time_are_listed():
    c = FakeContainer("et_mealie.1.abc", status="exited", labels={"com.docker.swarm.service.name": "et_mealie"})
    c.attrs["State"]["FinishedAt"] = "2026-11-30T10:00:00.123456789Z"
    never = FakeContainer("kb-web", status="running")
    never.attrs["State"]["FinishedAt"] = "0001-01-01T00:00:00Z"
    o, _ = ops(c, never)
    rows = {r["name"]: r for r in o.list_containers()}
    assert rows["et_mealie.1.abc"]["swarm_service"] == "et_mealie"
    assert rows["et_mealie.1.abc"]["finished_at"].startswith("2026-11-30T10:00:00")
    assert rows["kb-web"]["finished_at"] == "", "Docker's zero time means it never stopped"


def test_the_engine_is_only_contacted_when_a_tool_is_called(monkeypatch):
    import docker

    def unreachable():
        raise docker.errors.DockerException("tunnel down")

    monkeypatch.setattr(docker, "from_env", unreachable)
    server = build_server(read_only=True, prefix="leo_")  # starts fine with the engine unreachable
    assert server is not None
    with pytest.raises(docker.errors.DockerException):
        DockerOps().list_containers()
