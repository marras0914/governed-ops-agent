"""The real reader against a stand-in Docker client: it maps inspect output and never calls anything that writes."""

from datetime import UTC, datetime

from opsagent.tools.docker_read import DockerReader, _ts


class FakeContainer:
    attrs = {
        "Created": "2026-11-25T17:51:12.123456789Z",
        "RestartCount": 6,
        "State": {"Status": "restarting", "ExitCode": 1, "OOMKilled": False, "Health": {"Status": "unhealthy"}},
        "Config": {"Image": "family-app:latest"},
    }

    def __init__(self):
        self.calls = []

    def logs(self, tail, timestamps):
        self.calls.append(("logs", tail))
        return b"line one\nError: Cannot find module '/app/x.js'\n"

    def __getattr__(self, name):  # restart, stop, kill, exec_run...: any of these is a bug
        raise AssertionError(f"the reader must not call {name}")


class FakeClient:
    def __init__(self, c):
        self.containers = self
        self.c = c

    def get(self, name):
        if name == "gone":
            from docker.errors import NotFound

            raise NotFound("no such container")
        return self.c


def test_maps_inspect_and_logs():
    c = FakeContainer()
    f = DockerReader(FakeClient(c)).inspect("family-app")
    assert (f.status, f.exit_code, f.restart_count, f.health, f.image) == ("restarting", 1, 6, "unhealthy", "family-app:latest")
    assert f.created_at == datetime(2026, 11, 25, 17, 51, 12, 123456, tzinfo=UTC)
    assert f.logs[-1].startswith("Error: Cannot find module")
    assert c.calls == [("logs", 50)]


def test_missing_container():
    assert DockerReader(FakeClient(FakeContainer())).inspect("gone").exists is False


def test_timestamps():
    assert _ts("2026-11-25T17:51:12Z") == datetime(2026, 11, 25, 17, 51, 12, tzinfo=UTC)
    assert _ts(None) is None
