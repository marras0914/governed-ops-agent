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


def test_a_replaced_swarm_task_is_not_trouble():
    from opsagent.watch import replaced_services

    rows = [{"name": "et_mealie.1.old", "status": "exited", "exit_code": 255, "swarm_service": "et_mealie",
             "finished_at": "2026-12-03T17:59:00Z"},
            {"name": "et_mealie.1.new", "status": "running", "swarm_service": "et_mealie"}]
    assert not in_trouble(rows[0], NOW, replaced_services(rows))
    assert in_trouble(rows[0], NOW, set()), "without a running replacement it is trouble"


def test_an_exit_older_than_an_hour_is_old_news():
    old = {"status": "exited", "exit_code": 1, "finished_at": "2026-12-03T16:30:00.123456789Z"}
    fresh = {"status": "exited", "exit_code": 1, "finished_at": "2026-12-03T17:30:00Z"}
    assert not in_trouble(old, NOW) and in_trouble(fresh, NOW)


def test_a_read_only_hosts_incidents_have_their_own_threads():
    from opsagent.state import Incident

    leo = incident_for({"name": "family-hub", "status": "restarting"}, "2026-12-03T17:47:00+00:00", NOW, host="leo")
    assert leo.thread_id == "triage/leo/family-hub/2026-12-03T17:47Z" and leo.read_only
    assert not Incident(container="family-hub").read_only


class RemoteGateway:
    """A read-only host's tools (leo's, or any other name): a crash-looping app after a deploy (the rules would
    propose a rollback)."""

    def __init__(self, name, host="leo"):
        self.name, self.host, self.calls = name, host, []

    def call(self, tool, args, timeout=None):
        self.calls.append(tool)
        assert tool.startswith(f"{self.host}_"), f"a {self.host} watcher must only use {self.host}'s tools, not {tool}"
        if tool == f"{self.host}_list_containers":
            return [{"name": self.name, "status": "restarting", "health": "none", "exit_code": 1}]
        if tool == f"{self.host}_get_container":
            return {"status": "restarting", "exit_code": 1, "restart_count": 6, "image": "family-hub:latest",
                    "previous_image": "family-hub:previous", "created_at": "2026-12-03T17:47:00+00:00",
                    "observed_at": "2026-12-03T17:50:00+00:00"}
        return ["Error: Cannot find module '/app/money-server.js'"]


def fake_notifier(monkeypatch):
    sent = []

    class FakeNotifier:
        name = "fake"

        def report(self, text):
            sent.append(text)

        def ask(self, request, store):
            raise AssertionError("a read-only host must never ask for approval")

    monkeypatch.setattr(runs, "notifier", lambda: FakeNotifier())
    return sent


@pytest.mark.parametrize("host", ["leo", "prod3"])
def test_a_read_only_incident_is_reported_with_advice_never_paused_or_acted_on(monkeypatch, host):
    sent = fake_notifier(monkeypatch)
    monkeypatch.setattr(runs, "dsn", lambda: None)
    monkeypatch.setattr(runs, "writer", lambda: (_ for _ in ()).throw(AssertionError(f"no writer for {host}")))
    gw = RemoteGateway("family-hub", host)
    out = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host=host)
    s = out[0]
    assert s["host"] == host and s["proposal"] == "rollback" and s["status"] == "done"
    assert s["thread"].startswith(f"triage/{host}/family-hub/")
    assert s["path"] == ["gather", "classify", "explain", "decide"], "no approve, no act"
    assert s["notified"] == "reported, read-only (fake)"
    assert len(sent) == 1 and sent[0].startswith(f"{host}: family-hub")
    assert "Suggested: roll it back" in sent[0] and "Read-only: nothing was changed" in sent[0]


class SharedHostGateway(RemoteGateway):
    """A shared host: one team's crash-looping app next to someone else's, both in trouble."""

    def call(self, tool, args, timeout=None):
        if tool == f"{self.host}_list_containers":
            self.calls.append(tool)
            return [{"name": "billing-api", "image": "acme/billing-api:latest", "status": "restarting", "exit_code": 1},
                    {"name": "family-hub", "image": "family-hub:latest", "status": "restarting", "exit_code": 1}]
        if tool == f"{self.host}_get_container":
            self.calls.append(f"{tool}:{args['name']}")
        return super().call(tool, args, timeout)


def test_watch_images_limits_a_shared_host_to_one_team_s_apps(monkeypatch):
    from opsagent.rules import Policy

    sent = fake_notifier(monkeypatch)
    monkeypatch.setattr(runs, "dsn", lambda: None)
    gw = SharedHostGateway("unused", "prod3")
    out = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="prod3",
                policy=Policy(watch_images=["ACME/*"]))
    assert [s["container"] for s in out] == ["billing-api"]
    assert "prod3_get_container:family-hub" not in gw.calls, "an unwatched container isn't even read"
    assert len(sent) == 1 and sent[0].startswith("prod3: billing-api")

    gw = SharedHostGateway("unused", "prod3")
    everything = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="prod3", policy=Policy())
    assert {s["container"] for s in everything} == {"billing-api", "family-hub"}, "no watch_images: every container"


def test_a_read_only_incident_is_reported_once_however_often_the_watcher_looks(monkeypatch):
    if not __import__("os").environ.get("OPSAGENT_DB"):
        pytest.skip("needs Postgres (OPSAGENT_DB): one run per incident relies on checkpoints")
    import uuid

    sent = fake_notifier(monkeypatch)
    gw = RemoteGateway("app-" + uuid.uuid4().hex[:6])
    for _ in range(3):
        check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="leo")
    assert len(sent) == 1


def test_a_read_only_run_can_never_be_answered(monkeypatch):
    if not __import__("os").environ.get("OPSAGENT_DB"):
        pytest.skip("needs Postgres (OPSAGENT_DB)")
    import uuid

    from opsagent.state import Approval

    fake_notifier(monkeypatch)
    gw = RemoteGateway("app-" + uuid.uuid4().hex[:6])
    thread = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="leo")[0]["thread"]
    with pytest.raises(LookupError):
        runs.begin_answer(thread, Approval(decision="approve", by="someone"))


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

    sent = fake_notifier(monkeypatch)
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
