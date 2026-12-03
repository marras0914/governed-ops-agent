"""The watcher: what counts as trouble, one run per incident, and a pass through a fake gateway."""

from datetime import UTC, datetime

import pytest

from opsagent import runs
from opsagent.explain import plain
from opsagent.watch import check, in_trouble, incident_for

NOW = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)


@pytest.mark.parametrize(("c", "trouble"), [
    ({"status": "restarting"}, True),
    ({"status": "running", "health": "unhealthy"}, True),
    ({"status": "exited", "exit_code": 1}, True),
    ({"status": "exited", "exit_code": 137}, True),
    ({"status": "exited", "exit_code": 0}, False),     # finished its job
    ({"status": "exited", "exit_code": 143}, False),   # stopped on purpose
    ({"status": "running", "health": "healthy"}, False),
    ({"status": "running", "health": "starting"}, False),
])
def test_what_counts_as_trouble(c, trouble):
    assert in_trouble(c) is trouble


def test_a_bad_deploy_is_one_incident_however_long_it_loops():
    c = {"name": "demo-app", "status": "restarting", "health": "none"}
    a = incident_for(c, "2026-12-03T17:47:12+00:00", NOW)
    b = incident_for(c, "2026-12-03T17:47:12+00:00", NOW.replace(hour=23))
    assert a.thread_id == b.thread_id == "triage/demo-app/2026-12-03T17:47Z" and a.live


def test_the_api_and_cli_key_a_live_incident_like_the_watcher():
    from opsagent.state import ContainerFacts
    from opsagent.watch import live_incident

    class Reader:
        def inspect(self, name):
            return ContainerFacts(status="restarting", created_at="2026-12-03T17:47:12+00:00")

    watcher = incident_for({"name": "demo-app", "status": "restarting"}, "2026-12-03T17:47:12+00:00", NOW)
    assert live_incident(Reader(), "demo-app", "api", NOW).thread_id == watcher.thread_id


def test_an_old_container_going_bad_is_one_incident_per_day():
    c = {"name": "kb-web", "status": "running", "health": "unhealthy"}
    assert incident_for(c, "2026-10-01T08:00:00+00:00", NOW).thread_id == "triage/kb-web/2026-12-03"


class FakeGateway:
    def __init__(self):
        self.calls = []

    def call(self, tool, args, timeout=None):
        self.calls.append((tool, args.get("name")))
        if tool == "list_containers":
            return [{"name": "demo-app", "status": "restarting", "health": "none", "exit_code": 1},
                    {"name": "kb-web", "status": "running", "health": "healthy", "exit_code": 0},
                    {"name": "backup-job", "status": "exited", "health": "none", "exit_code": 0}]
        if tool == "get_container":
            return {"status": "restarting", "exit_code": 1, "restart_count": 6, "image": "demo-app:broken",
                    "previous_image": "demo-app:previous", "created_at": "2026-12-03T17:47:00+00:00",
                    "observed_at": "2026-12-03T17:50:00+00:00"}
        if tool == "get_logs":
            return ["Error: Cannot find module '/app/server.js'"]
        raise AssertionError(f"the watcher must not call {tool}")


def test_an_escalation_is_announced_once_however_often_the_watcher_looks(monkeypatch):
    if not __import__("os").environ.get("OPSAGENT_DB"):
        pytest.skip("needs Postgres (OPSAGENT_DB): one run per incident relies on checkpoints")
    import uuid

    from opsagent.notify import telegram as tgmod

    sent = []

    class FakeTelegram:
        chat_id, ready, allowed = 1, True, {1}

        def call(self, method, **params):
            sent.append(params.get("text", ""))
            return {"message_id": 1}

    monkeypatch.setattr(tgmod.Telegram, "from_env", classmethod(lambda cls: FakeTelegram()))
    gw = FakeGateway()
    name = "oom-" + uuid.uuid4().hex[:6]
    gw.call = lambda tool, args, timeout=None, _orig=FakeGateway.call: (
        [{"name": name, "status": "exited", "health": "none", "exit_code": 137}] if tool == "list_containers" else
        {"status": "exited", "exit_code": 137, "oom_killed": True, "created_at": "2026-12-03T17:00:00+00:00",
         "observed_at": "2026-12-03T17:50:00+00:00"} if tool == "get_container" else ["heap out of memory"])
    for _ in range(3):
        out = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None)
    assert out[0]["proposal"] == "escalate"
    assert len([t for t in sent if "needs a person" in t]) == 1


def test_one_pass_triages_only_the_container_in_trouble_and_never_writes(monkeypatch):
    monkeypatch.setattr(runs, "dsn", lambda: None)
    for k in ("TELEGRAM_BOT_TOKEN", "CORDON_URL"):
        monkeypatch.delenv(k, raising=False)
    gw = FakeGateway()
    out = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None)
    assert [s["container"] for s in out] == ["demo-app"]
    assert out[0]["proposal"] == "rollback" and out[0]["live"] is True
    assert {t for t, _ in gw.calls} == {"list_containers", "get_container", "get_logs"}
