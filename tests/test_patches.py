"""Proposed fixes (patches.py): what a kept patch may be, that it must apply to the image's code, that it reaches the
run, the cards and the API summary, that nothing is ever applied, and that every failure only means no patch."""

import subprocess

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from opsagent import doctor, patches, runs
from opsagent.graph import approval_request, build_graph
from opsagent.notify.teams import report_card, request_card
from opsagent.notify.telegram import Telegram, fenced_html, request_text
from opsagent.patches import Rejected, check, extract, parse, propose
from opsagent.sources import CodeHinter, code_check
from opsagent.state import Category, ContainerFacts, Diagnosis, Incident, TriageState
from opsagent.tools.docker_read import FixtureReader

from test_sources import PY_LOGS, crash_loop, facts, mirrored  # noqa: F401  (mirrored is a fixture)

GOOD = """--- a/src/util/helpers.py
+++ b/src/util/helpers.py
@@ -28,5 +28,5 @@
 helper line 28
 helper line 29
-helper line 30
+helper line 30 fixed
 helper line 31
 helper line 32
"""
ALLOWED = {"src/util/helpers.py"}


def state_for(sha):
    return TriageState(incident=Incident(container="your-app"), facts=facts(PY_LOGS, sha),
                       diagnosis=Diagnosis(category=Category.CRASH_LOOP, evidence=["restarted 6 times"]))


# ---- reading the model's answer ----
def test_extract_takes_the_fenced_diff_or_nothing():
    assert extract("NONE") == "" and extract("none.") == "" and extract("I can't tell.") == ""
    assert extract(f"Here you go:\n```diff\n{GOOD}```\nThat should do it.") == GOOD
    assert extract("diff --git a/x b/x\n" + GOOD).startswith("diff --git")


def test_hunk_counts_are_recomputed_and_blank_lines_are_context():
    wrong = GOOD.replace("@@ -28,5 +28,5 @@", "@@ -28,9 +28,2 @@").replace(" helper line 31\n", "\n")
    out, files = check(wrong, ALLOWED)
    assert "@@ -28,5 +28,5 @@" in out and "\n \n" in out
    assert (files[0].added, files[0].removed) == (1, 1)


# ---- what a patch may be ----
@pytest.mark.parametrize("diff, why", [
    (GOOD.replace("src/util/helpers.py", "src/other.py"), "isn't one of the files read"),
    (GOOD.replace("src/util/helpers.py", "Dockerfile"), "never proposed"),
    (GOOD.replace("src/util/helpers.py", "deploy/docker-compose.prod.yml"), "never proposed"),
    (GOOD.replace("src/util/helpers.py", "package.json"), "never proposed"),
    (GOOD.replace("src/util/helpers.py", "config/settings.py"), "never proposed"),
    (GOOD.replace("src/util/helpers.py", ".github/workflows/ci.py"), "never proposed"),
    (GOOD.replace("src/util/helpers.py", ".env.production"), "never proposed"),
    (GOOD.replace("a/src/util/helpers.py", "/dev/null"), "adds or deletes"),
    (GOOD.replace("+++ b/src/util/helpers.py", "+++ b/src/util/renamed.py"), "renames"),
    (GOOD.replace("src/util/helpers.py", "../outside.py"), "outside the repository"),
    ("diff --git a/x b/x\nnew file mode 100644\n" + GOOD, "plain edit"),
    ("diff --git a/x b/x\nBinary files a/x and b/x differ\n", "plain edit"),
    (GOOD.replace("-helper line 30\n+helper line 30 fixed\n", ""), "changes nothing"),
    (GOOD.replace(" helper line 32\n", "?? not a diff line\n"), "isn't context"),
])
def test_what_is_never_kept(diff, why):
    with pytest.raises(Rejected, match=why):
        check(diff, ALLOWED)


def test_size_limits():
    many = "".join(GOOD.replace("helpers", f"h{i}") for i in range(4))
    with pytest.raises(Rejected, match="4 files"):
        check(many, {f"src/util/h{i}.py" for i in range(4)})
    big = GOOD.replace("+helper line 30 fixed\n", "".join(f"+added {i}\n" for i in range(50)))
    with pytest.raises(Rejected, match="51 lines"):
        check(big, ALLOWED)
    wide = GOOD.replace("helper line 30 fixed", "x" * 3100)
    with pytest.raises(Rejected, match="characters"):
        check(wide, ALLOWED)


def test_a_removed_line_that_looks_like_a_header_stays_in_the_hunk():
    diff = GOOD.replace("-helper line 30\n", "-helper line 30\n--- a sql comment\n")
    assert parse(diff)[0].removed == 2


# ---- it must apply to the image's code ----
def test_a_patch_is_kept_only_when_it_applies_at_the_image_s_commit(mirrored):
    src, sha = mirrored
    state = state_for(sha)
    ctx = src.context(state.facts)
    patch, note = propose(src, FakeListChatModel(responses=[f"```diff\n{GOOD}```"]), state, ctx)
    assert note == "" and patch == check(GOOD, ALLOWED)[0]
    stale = GOOD.replace("helper line 29", "a line that isn't there")
    patch, note = propose(src, FakeListChatModel(responses=[stale]), state, ctx)
    assert patch == "" and "doesn't apply cleanly" in note
    assert propose(src, FakeListChatModel(responses=["NONE"]), state, ctx) == ("", "the model proposed no change")
    assert propose(src, None, state, ctx) == ("", "no model to ask")


def test_nothing_is_written_to_the_mirror(mirrored):
    src, sha = mirrored
    mirror = src.mirror_path(runs_url())
    before = subprocess.run(["git", "for-each-ref"], cwd=mirror, capture_output=True, text=True).stdout
    state = state_for(sha)
    propose(src, FakeListChatModel(responses=[GOOD]), state, src.context(state.facts))
    after = subprocess.run(["git", "for-each-ref"], cwd=mirror, capture_output=True, text=True).stdout
    assert before == after
    assert not (mirror / "worktrees").exists()


def runs_url():
    from test_sources import URL

    return URL


def test_any_failure_is_only_no_patch(mirrored):
    src, sha = mirrored
    state = state_for(sha)

    class Down:
        def invoke(self, messages):
            raise TimeoutError

    assert propose(src, Down(), state, src.context(state.facts)) == ("", "no patch (TimeoutError)")


# ---- the hinter, the run, the cards ----
def test_the_hinter_proposes_only_when_asked(mirrored):
    src, sha = mirrored
    state = state_for(sha)
    model = FakeListChatModel(responses=["helpers.py line 30.", GOOD])
    hint, refs, patch = CodeHinter(src, model, propose=True)(state)
    assert hint == "helpers.py line 30." and refs and "+helper line 30 fixed" in patch
    assert len(CodeHinter(src, FakeListChatModel(responses=["h"]))(state)) == 2


def test_the_setting(monkeypatch):
    assert not patches.enabled()
    monkeypatch.setenv("OPSAGENT_PROPOSE_PATCHES", "1")
    assert patches.enabled()
    monkeypatch.setenv("SOURCE_GIT_HOSTS", "git.example.test")
    assert runs.coder(None, Incident(container="x", live=True)).propose


class Coder:
    def __init__(self, patch=GOOD):
        self.patch = patch

    def __call__(self, state):
        return "It fails at helpers.py:30.", ["your-app src/util/helpers.py:30 @ abc12345"], self.patch


def test_the_patch_lands_in_the_run_the_request_and_the_summary():
    data = crash_loop()
    out = TriageState.model_validate(build_graph(FixtureReader(data), coder=Coder()).invoke(
        TriageState(incident=Incident.model_validate(data["incident"]))))
    assert out.patch == GOOD and approval_request(out)["patch"] == GOOD
    assert out.path == ["gather", "classify", "explain", "decide"], "no new step, and nothing applies it"
    assert runs.summary(out, "t", waiting=False)["patch"] == GOOD
    out = TriageState.model_validate(build_graph(FixtureReader(data), coder=Coder(patch="")).invoke(
        TriageState(incident=Incident.model_validate(data["incident"]))))
    assert "patch" not in approval_request(out)


def test_triage_hands_the_code_step_to_the_graph(monkeypatch):
    seen = {}

    def fake_build_graph(*a, **kw):
        seen.update(kw)
        raise RuntimeError("stop here")

    marker = object()
    monkeypatch.setattr(runs, "build_graph", fake_build_graph)
    monkeypatch.setattr(runs, "coder", lambda explainer, incident: marker)
    monkeypatch.setattr(runs, "dsn", lambda: "")
    with pytest.raises(RuntimeError, match="stop here"):
        list(runs.triage(None, Incident(container="x", live=True), None))
    assert seen["coder"] is marker, "a live run reads the code (it didn't, before)"


REQ = {"thread": "t", "container": "your-app", "category": "crash_loop", "evidence": ["e"], "explanation": "x",
       "action": "restart", "reason": "r", "patch": GOOD.replace("fixed", "<fixed>")}


def test_teams_shows_the_patch_in_a_fixed_width_font():
    body = request_card(REQ)["attachments"][0]["content"]["body"]
    mono = [b["inlines"][0]["text"] for b in body if b["inlines"][0].get("fontType") == "Monospace"]
    assert mono[0] == "--- a/src/util/helpers.py" and "+helper line 30 <fixed>" in mono and "```" not in mono
    assert any("not applied" in b["inlines"][0]["text"] for b in body)
    report = report_card("host: your-app (crash loop)\n\nexplained" + runs.code_lines({"patch": GOOD}))
    mono = [b["inlines"][0]["text"] for b in report["attachments"][0]["content"]["body"]
            if b["inlines"][0].get("fontType") == "Monospace"]
    assert len(mono) == len(GOOD.strip().splitlines())


def test_telegram_shows_the_patch_escaped_in_pre():
    tg = request_text(REQ)
    assert "<pre>--- a/src/util/helpers.py" in tg and "+helper line 30 &lt;fixed&gt;" in tg
    assert fenced_html("a <b>\n```\n-x <y>\n```\nend") == "a &lt;b&gt;\n<pre>-x &lt;y&gt;</pre>\nend"
    sent = []
    t = Telegram("tok", 1, {1}, http=lambda m, p: sent.append(p) or {"message_id": 1})
    t.report("title\n\nbody" + runs.code_lines({"patch": GOOD}))
    assert sent[0]["parse_mode"] == "HTML" and "<pre>" in sent[0]["text"]
    sent.clear()
    t.report("title\n\n" + "x" * 3000 + runs.code_lines({"patch": GOOD.replace("fixed", "y" * 1500)}))
    assert "parse_mode" not in sent[0] and "opsagent patch --thread" in sent[0]["text"] and len(sent[0]["text"]) <= 4096


# ---- code-check and doctor ----
def test_code_check_can_simulate_a_trace_and_propose(mirrored, monkeypatch):
    src, sha = mirrored
    monkeypatch.setenv("SOURCE_GIT_HOSTS", "git.example.test")
    monkeypatch.setenv("SOURCE_DIR", str(src.root))

    class Reader:
        def inspect(self, name):
            return ContainerFacts(status="running", image="yourorg/your-app:1", logs=["ok"], source_repo=runs_url(),
                                  source_commit=sha)

    import opsagent.explain as explain

    class Explainer:
        model = FakeListChatModel(responses=["line 30.", GOOD])

    monkeypatch.setattr(explain, "ModelExplainer", Explainer)
    out = []
    assert code_check(Reader(), "your-app", log=out.append, propose=True, frame=["src/util/helpers.py:30"],
                      error="ValueError: bad input") == 0
    text = "\n".join(out)
    assert "simulated" in text and "your-app src/util/helpers.py:30" in text
    assert "NOT applied" in text and "+helper line 30 fixed" in text


def test_doctor_patches_line(monkeypatch):
    assert doctor.check_patches()[0] == doctor.SKIP
    monkeypatch.setenv("OPSAGENT_PROPOSE_PATCHES", "1")
    assert doctor.check_patches()[0] == doctor.FAIL
    monkeypatch.setenv("SOURCE_GIT_HOSTS", "git.example.test")
    status, detail = doctor.check_patches()
    assert status == doctor.OK and "never applied" in detail
