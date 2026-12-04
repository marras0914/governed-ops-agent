"""What makes the stack portable: a site's policy file, the remote host's name, and `opsagent doctor`."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from opsagent.doctor import doctor
from opsagent.rules import ALWAYS_PROTECTED, Policy, is_protected, load_policy
from opsagent.tools.gateway import remote_host

ROOT = Path(__file__).resolve().parents[1]


# ---- policy ----

def test_without_a_file_the_built_in_policy_applies():
    assert load_policy("") == Policy()


def test_the_example_file_is_the_built_in_default():
    assert load_policy(str(ROOT / "config" / "policy.example.json")) == Policy()


def test_a_site_policy_replaces_the_list_but_never_unprotects_the_agent(tmp_path):
    f = tmp_path / "policy.json"
    f.write_text(json.dumps({"protected": ["*SQL*", "billing-*"], "crash_loop_restarts": 5}))
    p = load_policy(str(f))
    assert p.protected == ["*sql*", "billing-*", ALWAYS_PROTECTED] and p.crash_loop_restarts == 5
    assert is_protected("Billing-API", p) and is_protected("opsagent-gateway", p)
    assert not is_protected("adguard", p), "the site's list replaces the lab's"


@pytest.mark.parametrize("content", ["{not json", json.dumps({"protect": ["x"]}), json.dumps({"crash_loop_restarts": 0})])
def test_a_broken_policy_file_stops_the_process(tmp_path, content):
    f = tmp_path / "policy.json"
    f.write_text(content)
    with pytest.raises(SystemExit, match="OPSAGENT_POLICY"):
        load_policy(str(f))


def test_a_missing_policy_file_stops_the_process(tmp_path):
    with pytest.raises(SystemExit, match="OPSAGENT_POLICY"):
        load_policy(str(tmp_path / "nope.json"))


def test_the_policy_file_reaches_a_fresh_process(tmp_path):
    """The docker-ops server and the agent each read OPSAGENT_POLICY at start."""
    f = tmp_path / "policy.json"
    f.write_text(json.dumps({"protected": ["billing-*"]}))
    out = subprocess.run([sys.executable, "-c", "from opsagent.rules import DEFAULT_POLICY as p; print(p.protected)"],
                         env={**__import__("os").environ, "OPSAGENT_POLICY": str(f), "PYTHONPATH": str(ROOT / "src")},
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "['billing-*', 'opsagent-*']"


# ---- the remote host's name ----

@pytest.mark.parametrize("name", ["leo", "prod3", "a"])
def test_good_remote_host_names(monkeypatch, name):
    monkeypatch.setenv("OPSAGENT_REMOTE_HOST", name)
    assert remote_host() == name


@pytest.mark.parametrize("name", ["", "Prod3", "3prod", "prod-3", "prod_3", "x" * 17, "../etc"])
def test_bad_remote_host_names_stop_the_watcher(monkeypatch, name):
    monkeypatch.setenv("OPSAGENT_REMOTE_HOST", name)
    with pytest.raises(SystemExit):
        remote_host()


def test_cordon_config_builds_the_remote_server_from_the_name():
    node = __import__("shutil").which("node")
    if not node:
        pytest.skip("needs node")
    script = ("import(process.argv[1]).then(m => console.log(JSON.stringify(m.default.servers.map(s => "
              "[s.name, s.knownTools, s.args.includes('--read-only')]))))")
    cfg = (ROOT / "deploy" / "cordon.config.js").as_uri()

    def servers(**env):
        r = subprocess.run([node, "--input-type=module", "-e", script, cfg], capture_output=True, text=True,
                           env={"PATH": __import__("os").environ["PATH"], **env})
        return r.returncode, r.stdout, r.stderr

    code, out, _ = servers()
    assert code == 0 and [s[0] for s in json.loads(out)] == ["docker"]
    code, out, _ = servers(OPSAGENT_REMOTE_HOST="prod3")
    assert json.loads(out)[1] == ["prod3", ["prod3_list_containers", "prod3_get_container", "prod3_get_logs"], True]
    code, _, err = servers(OPSAGENT_REMOTE_HOST="prod-3")
    assert code != 0 and "OPSAGENT_REMOTE_HOST" in err


# ---- doctor ----

class FakeGateway:
    token = "t" * 32

    def __init__(self, tools, fail=()):
        self.tools, self.fail = tools, fail

    def list_tools(self):
        return list(self.tools)

    def call(self, tool, args, timeout=None):
        if tool in self.fail:
            raise RuntimeError("tunnel down")
        return [{"name": "a"}, {"name": "b"}]


LOCAL = ["list_containers", "get_container", "get_logs", "restart_container", "rollback_container"]
REMOTE = ["prod3_list_containers", "prod3_get_container", "prod3_get_logs"]


def run_doctor(monkeypatch, gw, **env):
    monkeypatch.delenv("OPSAGENT_DB", raising=False)
    monkeypatch.delenv("OPSAGENT_API_TOKEN", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    lines = []
    code = doctor(gw_factory=lambda: gw, log=lines.append)
    return code, {line.split()[1] if not line.startswith(("all", "1 ", "2 ", "3 ")) else "_": line for line in lines}


def test_doctor_reports_each_check_and_fails_without_a_database(monkeypatch):
    code, lines = run_doctor(monkeypatch, FakeGateway(LOCAL))
    assert code == 1
    assert lines["database"].startswith("FAIL") and lines["gateway"].startswith("ok")
    assert lines["remote"].startswith("skip") and lines["chat"].startswith("skip")


def test_doctor_checks_the_remote_host_is_read_only(monkeypatch):
    _, lines = run_doctor(monkeypatch, FakeGateway(LOCAL + REMOTE), OPSAGENT_REMOTE_HOST="prod3")
    assert lines["remote"].startswith("ok") and "read-only" in lines["remote"]
    _, lines = run_doctor(monkeypatch, FakeGateway(LOCAL + REMOTE + ["prod3_restart_container"]), OPSAGENT_REMOTE_HOST="prod3")
    assert lines["remote"].startswith("FAIL") and "prod3_restart_container" in lines["remote"]


def test_doctor_points_at_the_tunnel_when_the_remote_host_does_not_answer(monkeypatch):
    _, lines = run_doctor(monkeypatch, FakeGateway(LOCAL + REMOTE, fail={"prod3_list_containers"}), OPSAGENT_REMOTE_HOST="prod3")
    assert lines["remote"].startswith("FAIL") and "tunnel" in lines["remote"]


def test_doctor_catches_a_gateway_without_the_remote_hosts_tools(monkeypatch):
    _, lines = run_doctor(monkeypatch, FakeGateway(LOCAL), OPSAGENT_REMOTE_HOST="prod3")
    assert lines["remote"].startswith("FAIL") and "for the gateway too" in lines["remote"]


def test_doctor_flags_a_bad_channel_and_a_short_api_token(monkeypatch):
    _, lines = run_doctor(monkeypatch, FakeGateway(LOCAL), OPSAGENT_NOTIFY="pigeon", OPSAGENT_API_TOKEN="short")
    assert lines["chat"].startswith("FAIL") and lines["api"].startswith("FAIL")


def test_doctor_never_prints_secrets(monkeypatch):
    from opsagent.notify.telegram import Telegram

    monkeypatch.setattr(Telegram, "_http", lambda self, m, p: {"username": "opsagent_bot"})  # no network in tests
    _, lines = run_doctor(monkeypatch, FakeGateway(LOCAL), OPSAGENT_API_TOKEN="s3cret-" * 5,
                          TELEGRAM_BOT_TOKEN="123456:SECRETSECRETSECRETSECRETSECRET", TELEGRAM_CHAT_ID="1")
    text = "\n".join(lines.values())
    assert "s3cret" not in text and "SECRETSECRET" not in text
