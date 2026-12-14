"""Code context (sources.py): where an image's code is, which frames of a stack trace are the app's, which repository
file each names, what is read, what a cloud model may see of it, and that the token never shows."""

import base64
import shutil
import subprocess

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from opsagent import doctor, runs, sources
from opsagent.explain import cloud_logs, for_cloud
from opsagent.graph import approval_request, build_graph
from opsagent.notify.teams import request_card
from opsagent.notify.telegram import request_text
from opsagent.rules import Policy
from opsagent.sources import CodeHinter, Sources, code_prompt, frames, locate
from opsagent.state import Category, ContainerFacts, Diagnosis, Incident, TriageState
from opsagent.tools.docker_read import DockerReader, FixtureReader, source_labels

URL = "https://git.example.test/yourorg/project/_git/your-app"
NODE_LOGS = [
    "listening on 8080",
    "TypeError: Cannot read properties of undefined (reading 'id')",
    "    at handler (/app/dist/server.js:42:13)",
    "    at Layer.handle [as handle_request] (/app/node_modules/express/lib/router/layer.js:95:5)",
    "    at next (node:internal/process/task_queues:95:5)",
]
PY_LOGS = [
    "Traceback (most recent call last):",
    '  File "/usr/local/lib/python3.12/site-packages/worker/run.py", line 5, in run',
    "    job()",
    '  File "/srv/app/src/util/helpers.py", line 30, in go',
    "    raise ValueError('bad input')",
    "ValueError: bad input",
]


# ---- labels and locating the repository ----
def test_labels_give_the_repository_without_credentials_and_the_commit():
    labels = {"com.azure.dev.image.build.repository.uri": "https://someone@git.example.test/yourorg/project/_git/your-app",
              "com.azure.dev.image.build.sourceversion": "ABCDEF1234567890abcdef1234567890abcdef12", "other": "x"}
    assert source_labels(labels) == (URL, "abcdef1234567890abcdef1234567890abcdef12")


def test_oci_labels_win_and_a_bad_commit_or_scheme_is_dropped():
    assert source_labels({"org.opencontainers.image.source": "https://github.com/yourorg/your-app",
                          "com.azure.dev.image.build.repository.uri": URL,
                          "org.opencontainers.image.revision": "not a commit"}) == ("https://github.com/yourorg/your-app", "")
    assert source_labels({"org.opencontainers.image.source": "ssh://git@github.com/yourorg/x"}) == ("", "")
    assert source_labels({}) == ("", "")


def test_the_docker_reader_reads_the_source_labels():
    class C:
        attrs = {"State": {"Status": "running"}, "Config": {"Image": "yourorg/your-app:1", "Labels": {
            "org.opencontainers.image.source": "https://user:pw@github.com/yourorg/your-app",
            "org.opencontainers.image.revision": "0123456789abcdef0123456789abcdef01234567"}}}

        def logs(self, tail, timestamps):
            return b""

    class Client:
        containers = None

        def __init__(self):
            self.containers = self

        def get(self, name):
            return C()

    f = DockerReader(Client()).inspect("your-app")
    assert (f.source_repo, f.source_commit) == ("https://github.com/yourorg/your-app", "0123456789abcdef0123456789abcdef01234567")


def test_the_policy_names_the_repository_when_the_labels_dont():
    policy = Policy(sources={"YourOrg/Your-App*": URL + "?x=1"})
    assert policy.sources == {"yourorg/your-app*": URL + "?x=1"}
    assert locate(ContainerFacts(image="yourorg/your-app:2", source_commit="abc1234"), policy) == (URL, "abc1234")
    assert locate(ContainerFacts(image="yourorg/other:1"), policy) == ("", "")
    # the label wins over the policy
    assert locate(ContainerFacts(image="yourorg/your-app:2", source_repo="https://github.com/a/b"), policy)[0] == "https://github.com/a/b"


# ---- stack frames ----
def test_node_frames_skip_packages_and_the_runtime():
    found, errors = frames(NODE_LOGS)
    assert found == [("/app/dist/server.js", 42)]
    assert any("TypeError" in e for e in errors)


def test_python_frames_innermost_first():
    found, errors = frames(PY_LOGS)
    assert found == [("/srv/app/src/util/helpers.py", 30)]
    assert errors[-1] == "ValueError: bad input"


def test_only_the_last_trace_counts_and_no_trace_gives_error_lines():
    found, _ = frames(["    at old (/app/src/old.js:1:1)", "", "", "", "", "restarted"] + NODE_LOGS)
    assert found == [("/app/dist/server.js", 42)]
    found, errors = frames(["starting", "Error: connect ECONNREFUSED", "retrying"])
    assert found == [] and errors == ["Error: connect ECONNREFUSED"]


def test_mapping_container_paths_to_repository_files():
    tree = ["src/server.ts", "src/util/helpers.py", "packages/a/index.js", "packages/b/index.js", "README.md"]
    assert Sources.find("/srv/app/src/util/helpers.py", tree) == ("src/util/helpers.py", False)
    assert Sources.find("/app/dist/server.js", tree) == ("src/server.ts", True), "compiled output maps to its source"
    assert Sources.find("/app/index.js", tree) is None, "ambiguous: two index.js"
    assert Sources.find("/app/packages/b/index.js", tree) == ("packages/b/index.js", False)
    assert Sources.find("/app/nothing.js", tree) is None


# ---- reading a real (local) repository ----
def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def mirrored(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git isn't installed")
    work = tmp_path / "work"
    (work / "src" / "util").mkdir(parents=True)
    (work / "src" / "server.ts").write_text("\n".join(f"server line {i}" for i in range(1, 101)) + "\n")
    (work / "src" / "util" / "helpers.py").write_text("\n".join(f"helper line {i}" for i in range(1, 101)) + "\n")
    git("init", "-q", cwd=work)
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "first", cwd=work)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True).stdout.strip()
    src = Sources(["git.example.test"], token="", root=tmp_path / "sources")
    mirror = src.mirror_path(URL)
    mirror.parent.mkdir(parents=True)
    git("clone", "--bare", "-q", str(work), str(mirror), cwd=tmp_path)  # what the first sync would have made
    return src, sha


def facts(logs, sha, repo=URL):
    return ContainerFacts(status="restarting", image="yourorg/your-app:1", logs=logs, source_repo=repo, source_commit=sha)


def test_the_code_around_each_frame_is_read_at_the_image_s_commit(mirrored):
    src, sha = mirrored
    ctx = src.context(facts(PY_LOGS + NODE_LOGS[1:3], sha))
    assert [(s.path, s.line, s.approx) for s in ctx.snippets] == [("src/server.ts", 42, True)], "the last trace"
    ctx = src.context(facts(PY_LOGS, sha))
    s = ctx.snippets[0]
    assert (s.path, s.line, s.start, s.approx) == ("src/util/helpers.py", 30, 10, False)
    assert ">>   30 helper line 30" in s.text and "   10 helper line 10" in s.text and "helper line 51" not in s.text
    assert ctx.refs() == [f"your-app src/util/helpers.py:30 @ {sha[:8]}"]
    assert ctx.note == ""


def test_at_most_three_frames_and_8_kb(mirrored, monkeypatch):
    src, sha = mirrored
    logs = ["Error: x"] + [f"    at f{i} (/app/src/util/helpers.py:{10 + i * 5}:1)" for i in range(6)]
    ctx = src.context(facts(logs, sha))
    assert len(ctx.snippets) == 3
    monkeypatch.setattr(sources, "MAX_BYTES", 1000)
    ctx = src.context(facts(logs, sha))
    assert sum(len(s.text) for s in ctx.snippets) <= 1000


def test_every_failure_is_a_note_not_an_exception(mirrored):
    src, sha = mirrored
    assert "no repository known" in src.context(facts(PY_LOGS, sha, repo="")).note
    assert "no stack frames" in src.context(facts(["all good"], sha)).note
    assert "isn't in SOURCE_GIT_HOSTS" in src.context(facts(PY_LOGS, sha, repo="https://elsewhere.test/a/b")).note
    assert "isn't in SOURCE_GIT_HOSTS" in src.context(facts(PY_LOGS, sha, repo="http://git.example.test/a/b")).note
    assert "aren't in the repository" in src.context(facts(["  at x (/app/src/missing.js:3:1)"], sha)).note


# ---- the token ----
def test_the_token_goes_through_the_environment_only_and_never_into_an_error(monkeypatch, tmp_path):
    seen = {}

    def fake_run(args, **kw):
        seen["args"], seen["env"] = args, kw["env"]
        return subprocess.CompletedProcess(args, 128, b"", b"fatal: auth failed for s3cr3t-token-value\n")

    monkeypatch.setattr(sources.subprocess, "run", fake_run)
    monkeypatch.setenv("SOURCE_GIT_TOKEN", "s3cr3t-token-value")
    src = Sources(["git.example.test"], token="s3cr3t-token-value", root=tmp_path)
    with pytest.raises(sources.SourceError) as e:
        src.sync(URL)
    assert "s3cr3t" not in str(e.value) and "[token]" in str(e.value)
    assert not any("s3cr3t" in a for a in seen["args"]), "never on the command line"
    env = seen["env"]
    assert "SOURCE_GIT_TOKEN" not in env
    header = dict((env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"])))["http.extraHeader"]
    assert base64.b64decode(header.removeprefix("Authorization: Basic ")).decode() == "opsagent:s3cr3t-token-value"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_ALLOW_PROTOCOL"] == "https"
    assert "s3cr3t" not in repr(src)


def test_off_unless_hosts_are_set(monkeypatch):
    assert Sources.from_env() is None and sources.hinter_from_env() is None
    monkeypatch.setenv("SOURCE_GIT_HOSTS", " git.example.test , github.com ")
    assert Sources.from_env().hosts == ["git.example.test", "github.com"]


# ---- what a cloud model sees ----
LOGGED = ("Evidence: crash loop\n<logs>\nfailed for {\"email\": \"pat@example.org\", \"accountNumber\": \"12345678901\"} "
          "call 555-867-5309, ssn 123-45-6789, name=Jordan\n</logs>")


def test_log_lines_are_withheld_from_cloud_models_by_default():
    [(_, text)] = for_cloud([("human", LOGGED)])
    assert "withheld" in text and "Jordan" not in text and "555" not in text


def test_redacted_mode_keeps_the_lines_with_personal_data_masked(monkeypatch):
    monkeypatch.setenv("OPSAGENT_CLOUD_LOGS", "redacted")
    [(_, text)] = for_cloud([("human", LOGGED)])
    assert "failed for" in text and "withheld" not in text
    for secret in ("pat@example.org", "12345678901", "867-5309", "123-45-6789", "Jordan"):
        assert secret not in text, secret


def test_a_bad_cloud_logs_setting_withholds_and_doctor_says_so(monkeypatch):
    monkeypatch.setenv("OPSAGENT_CLOUD_LOGS", "everything")
    with pytest.raises(ValueError):
        cloud_logs()
    assert "withheld" in for_cloud([("human", LOGGED)])[0][1]
    assert doctor.check_cloud_logs()[0] == doctor.FAIL


def test_code_goes_to_the_cloud_redacted_and_the_logs_only_when_allowed(mirrored):
    src, sha = mirrored
    state = TriageState(incident=Incident(container="your-app"), facts=facts(PY_LOGS, sha),
                        diagnosis=Diagnosis(category=Category.CRASH_LOOP, evidence=["restarted 6 times"]))
    p = code_prompt(state, src.context(state.facts))
    assert "<code repository=\"your-app\"" in p and ">>   30 helper line 30" in p and "ValueError: bad input" in p
    [(_, text)] = for_cloud([("human", p)])
    assert ">>   30 helper line 30" in text and "ValueError: bad input" not in text


# ---- the code_hint step ----
class Hinter:
    def __init__(self, result=("It fails at helpers.py:30.", ["your-app src/util/helpers.py:30 @ abc12345"]), boom=False):
        self.result, self.boom, self.calls = result, boom, 0

    def __call__(self, state):
        self.calls += 1
        if self.boom:
            raise RuntimeError("broken")
        return self.result


def crash_loop():
    data = {"incident": {"container": "your-app", "reported": "restarting"},
            "facts": {"status": "restarting", "restart_count": 6, "exit_code": 1, "logs": PY_LOGS}}
    return data


def test_the_hint_lands_in_the_run_and_the_approval_request():
    data = crash_loop()
    out = TriageState.model_validate(build_graph(FixtureReader(data), coder=Hinter()).invoke(
        TriageState(incident=Incident.model_validate(data["incident"]))))
    assert out.code_hint == "It fails at helpers.py:30." and out.code_refs == ["your-app src/util/helpers.py:30 @ abc12345"]
    assert out.path == ["gather", "classify", "explain", "decide"], "no new step in the trajectory"
    req = approval_request(out)
    assert (req["code_hint"], req["code_refs"]) == (out.code_hint, out.code_refs)


def test_a_broken_hinter_doesn_t_stop_triage():
    data = crash_loop()
    out = TriageState.model_validate(build_graph(FixtureReader(data), coder=Hinter(boom=True)).invoke(
        TriageState(incident=Incident.model_validate(data["incident"]))))
    assert out.explanation and out.code_hint == "" and out.proposal is not None


def test_the_approval_request_only_carries_code_keys_when_there_is_a_hint():
    data = crash_loop()
    out = TriageState.model_validate(build_graph(FixtureReader(data)).invoke(
        TriageState(incident=Incident.model_validate(data["incident"]))))
    assert "code_hint" not in approval_request(out) and "code_refs" not in approval_request(out)


def test_replays_never_read_a_repository(monkeypatch):
    monkeypatch.setenv("SOURCE_GIT_HOSTS", "git.example.test")
    assert runs.coder(None, Incident(container="x", live=False)) is None
    assert isinstance(runs.coder(None, Incident(container="x", live=True)), CodeHinter)


def test_the_hinter_asks_the_model_and_keeps_the_refs_if_it_fails(mirrored):
    src, sha = mirrored
    state = TriageState(incident=Incident(container="your-app"), facts=facts(PY_LOGS, sha),
                        diagnosis=Diagnosis(category=Category.CRASH_LOOP, evidence=["e"]))
    hint, refs = CodeHinter(src, FakeListChatModel(responses=["helpers.py line 30 raises on bad input."]))(state)
    assert hint == "helpers.py line 30 raises on bad input." and refs == [f"your-app src/util/helpers.py:30 @ {sha[:8]}"]

    class Down:
        def invoke(self, messages):
            raise TimeoutError

    assert CodeHinter(src, Down())(state) == ("", refs)
    assert CodeHinter(src, None)(state) == ("", refs)


# ---- the cards ----
REQ = {"thread": "t", "container": "your-app", "category": "crash_loop", "evidence": ["e"], "explanation": "x",
       "action": "restart", "reason": "r"}


def test_cards_show_the_hint_and_what_was_read():
    r = {**REQ, "code_hint": "Line 30 <b>raises</b>.", "code_refs": ["your-app src/a.py:30 @ abc12345"]}
    texts = [i["text"] for b in request_card(r)["attachments"][0]["content"]["body"] for i in b["inlines"]]
    assert "Code: Line 30 <b>raises</b>." in texts and "Read: your-app src/a.py:30 @ abc12345" in texts
    tg = request_text(r)
    assert "Code: Line 30 &lt;b&gt;raises&lt;/b&gt;." in tg and "Read: your-app src/a.py:30" in tg
    assert not any(t.startswith(("Code:", "Read:")) for t in
                   [i["text"] for b in request_card(REQ)["attachments"][0]["content"]["body"] for i in b["inlines"]])


def test_reports_carry_the_hint():
    assert runs.code_lines({"code_hint": "h", "code_refs": ["a", "b"]}) == "\n\nCode: h\nRead: a; b"
    assert runs.code_lines({"code_hint": "", "code_refs": []}) == ""


# ---- doctor ----
def test_doctor_source_code_line(monkeypatch):
    assert doctor.check_sources()[0] == doctor.SKIP
    monkeypatch.setenv("SOURCE_GIT_HOSTS", "git.example.test")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/git")
    status, detail = doctor.check_sources()
    assert status == doctor.FAIL and "SOURCE_GIT_TOKEN isn't set" in detail
    monkeypatch.setenv("SOURCE_GIT_TOKEN", "s3cr3t-token-value")
    status, detail = doctor.check_sources()
    assert status == doctor.OK and "token set" in detail and "s3cr3t" not in detail
