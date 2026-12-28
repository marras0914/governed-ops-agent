"""A pm2 host, read-only: how its apps map onto containers, the read script on the host, and a watcher pass."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from opsagent import runs
from opsagent.explain import plain
from opsagent.mcp_server import pm2_ops
from opsagent.mcp_server.pm2_ops import Pm2Error, Pm2Ops, https_repo
from opsagent.rules import Policy, classify
from opsagent.state import ContainerFacts
from opsagent.tools.gateway import GatewayReader
from opsagent.watch import check, in_trouble

NOW = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)
MS = lambda dt: dt.timestamp() * 1000  # noqa: E731


def app(name="pricing", **kw):
    base = {"name": name, "status": "online", "exit_code": None, "restarts": 0, "unstable_restarts": 0,
            "started_at": MS(NOW - timedelta(days=7)), "autorestart": True,
            "repo": "git@azure:v3/Acme/Billing/pricing", "commit": "14867c801713f3128b57d76d4da8d8d14fbf9d80",
            "branch": "main", "error_log": {"size": 10, "mtime": MS(NOW - timedelta(days=7))}, "healthcheck": None}
    return {**base, **kw}


def ops(apps=(), saved=None, daemon=True, logs=None, host=None):
    calls = []

    def run(*request):
        calls.append(request)
        if request[0] == "list":
            return {"now": MS(NOW), "daemon": daemon, "apps": list(apps) if daemon else [],
                    "saved": saved if saved is not None else [a["name"] for a in apps]}
        if request[0] == "host":
            return host or {"now": MS(NOW), "boot": MS(NOW - timedelta(days=3)), "startup_tasks": []}
        return {"name": request[1], "source": "error log", "lines": logs or []}

    o = Pm2Ops(run, now=lambda: NOW)
    o.calls = calls
    return o


def by_name(rows):
    return {r["name"]: r for r in rows}


def test_a_running_app_is_a_running_container_and_not_trouble():
    row = by_name(ops([app()]).list_containers())["pricing"]
    assert row == {"name": "pricing", "status": "running", "image": "pm2:pricing", "health": "none", "exit_code": None,
                   "swarm_service": "", "finished_at": "", "kind": "pm2",
                   "restarts": 0, "started_at": (NOW - timedelta(days=7)).isoformat(), "healthcheck": None}
    assert not in_trouble(row, NOW)


@pytest.mark.parametrize(("pm2", "status", "code", "trouble"), [
    ({"status": "errored", "exit_code": 2}, "exited", 2, True),
    ({"status": "errored", "exit_code": None}, "exited", 1, True),   # crashed, pm2 gave up, no code recorded
    ({"status": "stopped", "exit_code": 1}, "exited", 0, False),     # someone ran pm2 stop: a decision
    ({"status": "launching"}, "restarting", None, True),
    ({"status": "waiting restart", "exit_code": 1}, "restarting", 1, True),
    ({"status": "online", "restarts": 4, "started_at": MS(NOW - timedelta(minutes=2))}, "restarting", None, True),
    ({"status": "online", "restarts": 4, "started_at": MS(NOW - timedelta(hours=2))}, "running", None, False),
])
def test_pm2_states_map_onto_container_states(pm2, status, code, trouble):
    row = by_name(ops([app(**pm2)]).list_containers())["pricing"]
    assert (row["status"], row["exit_code"], in_trouble(row, NOW)) == (status, code, trouble)


def test_an_app_that_vanished_from_pm2_is_trouble_and_missing():
    # pm2 had the app saved, but the process was simply gone: nothing crashed, so pm2 itself said nothing.
    o = ops([app("extract")], saved=["extract", "pricing"])
    row = by_name(o.list_containers())["pricing"]
    assert row["missing"] and row["exit_code"] == -1 and in_trouble(row, NOW)
    facts = ContainerFacts.model_validate(o.get_container("pricing"))
    assert not facts.exists
    assert classify(facts).evidence[0] == "not running: saved in pm2 but not running"


def test_a_stopped_daemon_makes_every_saved_app_missing():
    o = ops([app("a"), app("b")], daemon=False)
    rows = o.list_containers()
    assert {r["name"] for r in rows} == {"a", "b"} and all(r["missing"] for r in rows)
    assert {r["why"] for r in rows} == {"the pm2 daemon isn't running"}
    assert o.get_container("a")["health_detail"] == "the pm2 daemon isn't running"


def test_a_failed_healthcheck_task_makes_the_app_unhealthy():
    hc = {"task": "pricing-healthcheck", "state": "Ready", "result": 1, "last_run": "2026-12-17T17:50:00Z"}
    o = ops([app(healthcheck=hc)])
    row = by_name(o.list_containers())["pricing"]
    assert row["health"] == "unhealthy" and in_trouble(row, NOW)
    facts = ContainerFacts.model_validate(o.get_container("pricing"))
    assert classify(facts).evidence[0] == "unhealthy: its scheduled task pricing-healthcheck last finished with result 1"


@pytest.mark.parametrize("result", [0, 0x41301, 0x41303, None])
def test_a_healthcheck_that_passed_is_running_or_never_ran_is_fine(result):
    hc = {"task": "pricing-healthcheck", "state": "Ready", "result": result, "last_run": None}
    assert by_name(ops([app(healthcheck=hc)]).list_containers())["pricing"]["health"] == "none"


def test_a_fresh_error_log_write_makes_the_app_unhealthy_but_not_right_after_a_start():
    written = {"size": 99, "mtime": MS(NOW - timedelta(minutes=3))}
    facts = ops([app(error_log=written)]).get_container("pricing")
    assert facts["health"] == "unhealthy" and facts["health_detail"] == "it wrote to its error log 3 min ago"
    old = {"size": 99, "mtime": MS(NOW - timedelta(hours=2))}
    assert ops([app(error_log=old)]).get_container("pricing")["health"] == "none"
    # pm2 apps often write a warning as they start: that's the start, not an incident
    started = app(started_at=MS(NOW - timedelta(minutes=4)), error_log={"size": 9, "mtime": MS(NOW - timedelta(minutes=4) + timedelta(seconds=2))})
    assert ops([started]).get_container("pricing")["health"] == "none"


def test_get_container_carries_the_source_for_code_context():
    from opsagent.sources import locate

    facts = ContainerFacts.model_validate(ops([app(repo="git@github.com:acme/pricing.git")]).get_container("pricing"))
    assert facts.source_repo == "https://github.com/acme/pricing"
    assert facts.source_commit == "14867c801713f3128b57d76d4da8d8d14fbf9d80"
    assert facts.created_at == NOW - timedelta(days=7) and facts.previous_image is None

    # An origin it can't turn into https (an ssh-config alias, a v3/ path): the policy's sources map, by pm2:<app>
    facts = ContainerFacts.model_validate(ops([app()]).get_container("pricing"))
    assert facts.source_repo == ""
    policy = Policy(sources={"pm2:pricing": "https://git.example.com/acme/billing/pricing"})
    assert locate(facts, policy) == ("https://git.example.com/acme/billing/pricing", "14867c801713f3128b57d76d4da8d8d14fbf9d80")


@pytest.mark.parametrize(("url", "https"), [
    ("https://git.example.com/acme/pricing", "https://git.example.com/acme/pricing"),
    ("git@github.com:acme/pricing.git", "https://github.com/acme/pricing"),
    ("ssh://git@gitlab.example.org/acme/pricing.git", "https://gitlab.example.org/acme/pricing"),
    ("git@ssh.example.com:v3/Acme/Billing/pricing", ""),  # its https form is a different path: the policy's map
    ("git@somealias:acme/pricing.git", ""),   # an ssh-config alias: no way to know the real host
    ("", ""),
])
def test_https_repo(url, https):
    assert https_repo(url) == https


def test_logs_are_asked_for_by_a_checked_name_and_a_bounded_count():
    o = ops([app()], logs=["Error: connect ETIMEDOUT"])
    assert o.get_logs("pricing", 50) == ["Error: connect ETIMEDOUT"]
    assert o.get_logs("pricing", 10_000) and o.calls[-1] == ("logs", "pricing", "200")
    before = len(o.calls)
    assert o.get_logs("x; whoami", 5) == [] and len(o.calls) == before, "a name that isn't a name isn't sent"


def test_there_are_no_write_tools():
    pytest.importorskip("mcp")
    import asyncio

    server = pm2_ops.build_server(ops([app()]), prefix="jobs_")
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == {"jobs_list_containers", "jobs_get_container", "jobs_get_logs", "jobs_get_host"}


def test_the_ssh_runner_sends_the_request_and_reads_the_json(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout='banner\n{"now": 1, "daemon": true, "apps": [], "saved": []}\n', stderr="")

    monkeypatch.setattr(pm2_ops.subprocess, "run", fake_run)
    run = pm2_ops.ssh_runner("DOMAIN\\svc", "box.example", "/keys/pm2/key", "/keys/pm2/known_hosts")
    assert run("list")["daemon"] is True
    cmd = seen["cmd"]
    assert cmd[-2:] == ["box.example", "list"] and ["-l", "DOMAIN\\svc"] == cmd[cmd.index("-l"):cmd.index("-l") + 2]
    assert "StrictHostKeyChecking=yes" in cmd and "BatchMode=yes" in cmd


@pytest.mark.parametrize(("stdout", "msg"), [
    ('{"error": "only \\"list\\" and \\"logs NAME LINES\\" are answered here"}', "only"),
    ("", "didn't answer with the read script's JSON"),
])
def test_the_ssh_runner_turns_refusals_and_silence_into_errors(monkeypatch, stdout, msg):
    monkeypatch.setattr(pm2_ops.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 255, stdout=stdout, stderr="Permission denied"))
    with pytest.raises(Pm2Error, match=msg):
        pm2_ops.ssh_runner("u", "h", "k", "kh")("list")


def test_the_pm2_host_needs_its_own_name(monkeypatch):
    from opsagent.tools.gateway import pm2_host, watched_hosts

    monkeypatch.setenv("OPSAGENT_REMOTE_HOST", "prod3")
    monkeypatch.setenv("OPSAGENT_PM2_HOST", "jobs")
    assert pm2_host() == "jobs" and watched_hosts() == ["prod3", "jobs"]
    monkeypatch.setenv("OPSAGENT_PM2_HOST", "prod3")
    with pytest.raises(SystemExit, match="different names"):
        pm2_host()
    monkeypatch.setenv("OPSAGENT_PM2_HOST", "jobs Archive")
    with pytest.raises(SystemExit, match="OPSAGENT_PM2_HOST"):
        pm2_host()


def test_a_pm2_hosts_reads_get_a_longer_time_limit(monkeypatch):
    from opsagent.tools import gateway

    seen = []

    async def fake_call(self, tool, args, timeout):
        seen.append((tool, timeout))
        return []

    monkeypatch.setattr(gateway.Gateway, "_call", fake_call)
    monkeypatch.setenv("OPSAGENT_PM2_HOST", "jobs")
    gw = gateway.Gateway("http://127.0.0.1:1/mcp", "t")
    for tool in ("jobs_list_containers", "prod3_list_containers", "list_containers", "restart_container"):
        gw.call(tool, {})
    assert seen == [("jobs_list_containers", gateway.PM2_READ_TIMEOUT), ("prod3_list_containers", gateway.READ_TIMEOUT),
                    ("list_containers", gateway.READ_TIMEOUT), ("restart_container", gateway.WRITE_TIMEOUT)]
    assert gateway.PM2_READ_TIMEOUT > pm2_ops.SSH_TIMEOUT, "pm2-ops' own error should arrive before the gateway gives up"


# ---- a watcher pass, through a gateway that fronts Pm2Ops ----

class Pm2Gateway:
    def __init__(self, o, host="jobs"):
        self.o, self.host, self.calls = o, host, []

    def call(self, tool, args, timeout=None):
        self.calls.append(tool)
        assert tool.startswith(f"{self.host}_"), f"a {self.host} watcher must only use {self.host}'s tools, not {tool}"
        method = getattr(self.o, tool.removeprefix(f"{self.host}_"))
        return method(**args)


def fake_notifier(monkeypatch):
    sent = []

    class FakeNotifier:
        name = "fake"

        def report(self, text, **kw):
            sent.append(text)

        def ask(self, request, store):
            raise AssertionError("a read-only host must never ask for approval")

    monkeypatch.setattr(runs, "notifier", lambda: FakeNotifier())
    monkeypatch.setattr(runs, "dsn", lambda: None)
    monkeypatch.setattr(runs, "writer", lambda: (_ for _ in ()).throw(AssertionError("no writer for a pm2 host")))
    return sent


def test_the_watcher_reports_a_vanished_app_and_ignores_the_docker_image_filter(monkeypatch):
    sent = fake_notifier(monkeypatch)
    gw = Pm2Gateway(ops([app("extract")], saved=["extract", "pricing"]))
    out = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="jobs",
                policy=Policy(watch_images=["acme/*"]))
    assert [s["container"] for s in out] == ["pricing"], "pm2 apps are watched whatever watch_images says"
    s = out[0]
    assert s["host"] == "jobs" and s["category"] == "missing" and s["proposal"] == "escalate"
    assert s["path"] == ["gather", "classify", "explain", "decide"], "no approve, no act"
    assert len(sent) == 1 and sent[0].startswith("jobs: pricing")
    assert "jobs_get_logs" not in gw.calls, "a missing app has no logs to read"


def test_the_watcher_reports_a_failed_healthcheck_with_its_logs(monkeypatch):
    sent = fake_notifier(monkeypatch)
    hc = {"task": "pricing-healthcheck", "state": "Ready", "result": 1, "last_run": "2026-12-17T17:50:00Z"}
    written = {"size": 300, "mtime": MS(NOW - timedelta(days=1))}  # since its start a week ago
    gw = Pm2Gateway(ops([app(healthcheck=hc, error_log=written)], logs=["Error: connect ETIMEDOUT 10.0.0.1:587"]))
    out = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="jobs")
    assert out[0]["category"] == "unhealthy" and out[0]["thread"] == "triage/jobs/pricing/2026-12-17"
    assert "jobs_get_logs" in gw.calls
    assert "Read-only: nothing was changed" in sent[0]


def test_logs_from_before_the_last_start_are_not_read():
    """An app up 10 days whose error log still ends in an old heap crash (pm2 never trims it), and whose healthcheck
    failed today: the crash is from an earlier run, so it isn't out of memory, and the logs are left out."""
    hc = {"task": "pricing-healthcheck", "state": "Ready", "result": 1, "last_run": "2026-12-17T16:05:00Z"}
    start = MS(NOW - timedelta(days=10))
    stale = app(healthcheck=hc, started_at=start, error_log={"size": 9000, "mtime": start + 20_000})  # start-up warnings
    gw = Pm2Gateway(ops([stale], logs=["FATAL ERROR: Allocation failed - JavaScript heap out of memory",
                                       "SyntaxError: Invalid or unexpected token"]))
    facts = GatewayReader(gw, "jobs").inspect("pricing")
    assert facts.logs_before_start and facts.logs == [] and "jobs_get_logs" not in gw.calls
    dx = classify(facts, Policy(), NOW)
    assert dx.category == "unhealthy" and dx.signatures == []
    assert "its logs are all from before its last start, so they were left out" in dx.evidence
    assert not pm2_ops.logs_before_start(app(started_at=start, error_log={"size": 0, "mtime": start})), \
        "an empty error log means the read script sends the output log instead, which may be current"


def test_a_failed_healthcheck_on_a_running_app_goes_to_a_person_not_a_restart(monkeypatch):
    sent = fake_notifier(monkeypatch)
    hc = {"task": "pricing-healthcheck", "state": "Ready", "result": 1, "last_run": "2026-12-17T16:05:00Z"}
    start = MS(NOW - timedelta(days=10))
    gw = Pm2Gateway(ops([app(healthcheck=hc, started_at=start, error_log={"size": 9000, "mtime": start})]))
    s = check(gw, explain_factory=lambda: plain, now=NOW, log=lambda m: None, host="jobs")[0]
    assert s["category"] == "unhealthy" and s["proposal"] == "escalate"
    assert "a person should look" in sent[0].lower() and "running but its healthcheck failed" in sent[0], sent[0]

    # an app that keeps writing errors is still a restart candidate: that's the process, not the healthcheck
    noisy = app(started_at=start, error_log={"size": 9000, "mtime": MS(NOW - timedelta(minutes=3))})
    facts = GatewayReader(Pm2Gateway(ops([noisy], logs=["something failed"])), "jobs").inspect("pricing")
    from opsagent.rules import decide
    from opsagent.state import Incident
    assert decide(Incident(container="pricing"), classify(facts, Policy(), NOW), facts, Policy()).action == "restart"


def test_the_daily_card_counts_pm2_apps(tmp_path, monkeypatch):
    from opsagent import daily

    class Gw:
        token = "t"

        def list_tools(self):
            return ["list_containers", "jobs_list_containers"]

        def call(self, tool, args):
            return ops([app("a"), app("b", status="errored", exit_code=3)], saved=["a", "b", "c"]).list_containers()

    item = daily.remote_item(Gw(), "jobs", Policy(watch_images=["acme/*"]), NOW)
    assert item.text.splitlines()[0] == "3 pm2 apps: 1 running; in trouble: b (exited), c (not running)" and not item.ok
    first, *apps = item.line().splitlines()
    assert first.startswith("⚠️ jobs: ")
    assert [a.split(":")[0] for a in apps] == ["· a", "⚠️ b", "⚠️ c"], "the apps in trouble are flagged, the rest aren't"


def test_the_daily_card_has_a_line_per_pm2_app_with_uptime_restarts_and_healthcheck(monkeypatch):
    from opsagent import daily

    monkeypatch.setenv("DAILY_TZ", "UTC")
    passed = {"task": "a-healthcheck", "state": "Ready", "result": 0, "last_run": "2026-12-17T17:00:00Z"}
    failed = {"task": "b-healthcheck", "state": "Ready", "result": 2, "last_run": "2026-12-17T17:30:00Z"}
    apps = [app("a", healthcheck=passed, restarts=1, started_at=MS(NOW - timedelta(days=2, hours=3))),
            app("b", healthcheck=failed), app("c", healthcheck={**passed, "result": 0x41303, "last_run": None})]

    class Gw:
        def call(self, tool, args):
            return ops(apps, saved=["a", "b", "c", "d"]).list_containers()

    lines = daily.remote_item(Gw(), "jobs", Policy(), NOW).text.splitlines()
    assert lines[1:] == ["· a: up 2 d 3 h, 1 restart; healthcheck passed Dec 17 17:00",
                         "⚠️ b: up 7 d 0 h, 0 restarts; healthcheck failed Dec 17 17:30 (result 0x2)",
                         "· c: up 7 d 0 h, 0 restarts; healthcheck never run",
                         "⚠️ d: not running (saved in pm2 but not running)"]


def test_a_running_but_unhealthy_app_is_not_counted_as_stopped():
    from opsagent import daily

    failed = {"task": "b-healthcheck", "state": "Ready", "result": 1, "last_run": "2026-12-17T17:30:00Z"}

    class Gw:
        def call(self, tool, args):
            return ops([app("a"), app("b", healthcheck=failed)]).list_containers()

    item = daily.remote_item(Gw(), "jobs", Policy(), NOW)
    assert item.text.splitlines()[0] == "2 pm2 apps: 2 running; in trouble: b (running, unhealthy)"


def test_a_good_day_leaves_out_the_app_lines():
    from opsagent import daily

    class Gw:
        def call(self, tool, args):
            return ops([app("a"), app("b", restarts=2)]).list_containers()

    item = daily.remote_item(Gw(), "jobs", Policy(), NOW)
    assert item.ok and item.text == "2 pm2 apps: 2 running; none in trouble", "the summary alone"


def test_get_host_says_whether_the_start_up_tasks_ran_since_the_boot():
    boot = NOW - timedelta(days=3)
    host = {"now": MS(NOW), "boot": MS(boot), "startup_tasks": [
        {"task": "lock-on-logon", "state": "Ready", "result": 0, "last_run": (boot + timedelta(minutes=1)).isoformat()},
        {"task": "pm2-resurrect", "state": "Ready", "result": 0, "last_run": (boot - timedelta(days=90)).isoformat()},
        {"task": "never", "state": "Ready", "result": 0x41303, "last_run": None},
        {"task": "broken", "state": "Ready", "result": 1, "last_run": (boot + timedelta(minutes=1)).isoformat()},
    ]}
    info = ops(host=host).get_host()
    assert info["boot_time"] == boot.isoformat()
    assert [(t["task"], t["since_boot"], t["failed"]) for t in info["startup_tasks"]] == [
        ("lock-on-logon", True, False), ("pm2-resurrect", False, False), ("never", False, False), ("broken", True, True)]


def test_the_daily_card_has_the_pm2_box(monkeypatch):
    from opsagent import daily

    monkeypatch.setenv("DAILY_TZ", "UTC")
    boot = NOW - timedelta(days=3, hours=2)

    def card(*tasks):
        o = ops(host={"now": MS(NOW), "boot": MS(boot), "startup_tasks": list(tasks)})
        return daily.box_item(Pm2Gateway(o), "jobs", NOW)

    ran = {"task": "lock-on-logon", "result": 0, "last_run": (boot + timedelta(minutes=1)).isoformat()}
    never = {"task": "pm2-resurrect", "result": 0x41303, "last_run": None}
    item = card(ran, never)
    assert item.ok and item.label == "jobs box"
    assert item.text == "up 3 d 2 h (since Dec 14 16:00); at start-up: lock-on-logon ran Dec 14 16:01, pm2-resurrect never run"

    # it ran once, long ago, but not after this boot: the start-up didn't happen as it should
    stale = card({**ran, "last_run": (boot - timedelta(days=90)).isoformat()})
    assert not stale.ok and stale.text.endswith("lock-on-logon hasn't run since the boot")
    failed = card({**ran, "result": 1})
    assert not failed.ok and "lock-on-logon failed Dec 14 16:01 (result 0x1)" in failed.text
    assert card().text == "up 3 d 2 h (since Dec 14 16:00)"


def test_the_daily_card_checks_the_pm2_box_only_for_the_pm2_host(monkeypatch):
    from opsagent import daily

    monkeypatch.setenv("OPSAGENT_PM2_HOST", "jobs")
    seen = []
    monkeypatch.setattr(daily, "remote_item", lambda gw, h, policy, now: seen.append(h) or daily.Item(h, "ok"))
    monkeypatch.setattr(daily, "box_item", lambda gw, h, now: seen.append(f"{h} box") or daily.Item(f"{h} box", "ok"))
    monkeypatch.setattr(daily, "runner", lambda proc, root: daily.Item("Runner", "ok"))
    daily.build(gw=None, host=["prod3", "jobs"], probe=lambda: "m", now=NOW)
    assert seen == ["prod3", "jobs", "jobs box"]


# ---- the read script on the host (node), without pm2: the parts that don't need a daemon ----

SCRIPT = Path(__file__).parents[1] / "deploy" / "pm2" / "opsagent-pm2-read.js"


def read_script(home, request):
    env = {**os.environ, "PM2_HOME": str(home), "SSH_ORIGINAL_COMMAND": request}
    r = subprocess.run(["node", str(SCRIPT)], capture_output=True, text=True, env=env, timeout=30)
    return r.returncode, json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_read_script_says_the_daemon_is_down_without_calling_pm2(tmp_path):
    (tmp_path / "dump.pm2").write_text(json.dumps([{"name": "pricing", "env": {"SECRET": "x"}}, {"name": "extract"}]))
    code, out = read_script(tmp_path, "list")
    assert code == 0 and out["daemon"] is False and out["saved"] == ["pricing", "extract"]
    assert "SECRET" not in json.dumps(out), "only names come out of pm2's saved list"


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_read_script_tells_the_boot_time_without_calling_pm2(tmp_path):
    code, out = read_script(tmp_path, "host")
    assert code == 0 and set(out) == {"now", "boot", "startup_tasks"} and 0 < out["boot"] <= out["now"]
    assert all(set(t) == {"task", "state", "result", "last_run"} for t in out["startup_tasks"])


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
@pytest.mark.parametrize("request_", ["restart pricing", "list; whoami", "logs ../../x 5", "logs pricing 5000", "", "pm2 kill",
                                      "host; whoami", "host x"])
def test_the_read_script_answers_only_list_and_logs(tmp_path, request_):
    code, out = read_script(tmp_path, request_)
    assert code == 2 and out["error"].startswith("only")
