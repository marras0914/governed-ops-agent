"""Draft pull requests (pullrequests.py): only after a person's go-ahead, only a patch that still passes every check,
a commit whose parent is the image's commit, a branch under opsagent/, a draft (never merged), one per run, and a
failure leaves nothing behind."""

import os
import subprocess
import uuid

import pytest

from opsagent import doctor, pullrequests, runs
from opsagent.pullrequests import AzureRepos, Refused, allowed_paths, azure_repo, branch_for, open_pr
from opsagent.sources import Sources
from opsagent.state import Category, Diagnosis, Incident, TriageState

from test_patches import GOOD
from test_sources import PY_LOGS, URL, facts, git, mirrored  # noqa: F401  (mirrored is a fixture)

THREAD = "triage/prod/your-app/2026-12-16T09:30Z"


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "1")
    monkeypatch.setenv("SOURCE_GIT_WRITE_TOKEN", "wr1te-t0ken")


def state_for(sha, patch=GOOD, live=True):
    return TriageState(
        incident=Incident(container="your-app", started="2026-12-16T09:30Z", live=live, host="prod"),
        facts=facts(PY_LOGS, sha), explanation="It keeps crashing on bad input.", explained_by="some-model",
        diagnosis=Diagnosis(category=Category.CRASH_LOOP, evidence=["restarted 6 times"]),
        code_hint="helpers.py:30 raises on bad input.", code_refs=[f"your-app src/util/helpers.py:30 @ {sha[:8]}"],
        patch=patch)


class Store:
    def __init__(self):
        self.rows = {}

    def claim(self, thread, by):
        if thread in self.rows:
            return self.rows[thread]
        self.rows[thread] = {"opened_by": by, "status": "opening", "branch": "", "url": "", "claimed_at": "now"}
        return None

    def opened(self, thread, branch, url):
        self.rows[thread].update(status="opened", branch=branch, url=url)

    def release(self, thread):
        if self.rows.get(thread, {}).get("status") == "opening":
            del self.rows[thread]


class Upstream(Sources):
    """Pushes go to a local bare repository standing in for the remote (the real one only speaks https)."""

    def __init__(self, path, **kw):
        super().__init__(["git.example.test"], token="wr1te-t0ken", **kw)
        self.path, self.pushes = path, []

    def git(self, *args, cwd=None, timeout=20, env=None):
        if args[0] == "push":
            self.pushes.append(args[-1])
            args = tuple(str(self.path) if a == URL else a for a in args)
            env = {**(env or {}), "GIT_ALLOW_PROTOCOL": "file"}
        return super().git(*args, cwd=cwd, timeout=timeout, env=env)


class Api:
    def __init__(self, fail_open=False):
        self.calls, self.fail_open = [], fail_open
        self.inner = AzureRepos("wr1te-t0ken", send=self.send)

    def send(self, method, url, body):
        self.calls.append((method, url, body))
        if method == "GET":
            return 200, {"defaultBranch": "refs/heads/main"}
        if self.fail_open:
            return 403, {"message": "TF401027: You need the Git 'PullRequestContribute' permission (wr1te-t0ken)."}
        return 201, {"pullRequestId": 42, "repository": {"webUrl": URL}}


@pytest.fixture
def world(mirrored, tmp_path):
    src, sha = mirrored
    upstream = tmp_path / "upstream.git"
    git("clone", "--bare", "-q", str(src.mirror_path(URL)), str(upstream), cwd=tmp_path)
    write = Upstream(upstream, root=src.root)
    return src, sha, write, upstream


def run(world, state=None, api=None, store=None, by="Marco", notes=None):
    src, sha, write, _ = world
    state = state or state_for(sha)
    return open_pr(THREAD, by, load=lambda t: state if t == THREAD else None, store=store if store is not None else Store(),
                   read_src=src, write_src=write, api=(api or Api()).inner,
                   notify=(notes.append if notes is not None else None), log=lambda m: None)


def out(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


# ---- the happy path ----
def test_an_approved_patch_becomes_a_draft_on_an_opsagent_branch_built_on_the_image_s_commit(world):
    src, sha, write, upstream = world
    api, store, notes = Api(), Store(), []
    res = run(world, api=api, store=store, notes=notes)
    assert res["status"] == "opened" and res["url"] == f"{URL}/pullrequest/42"
    branch = res["branch"]
    assert branch.startswith("opsagent/your-app-202612160930-")
    head = out("rev-parse", f"refs/heads/{branch}", cwd=upstream).strip()
    assert out("rev-parse", f"{head}^", cwd=upstream).strip() == sha, "its parent is the image's commit"
    assert out("diff", "--name-only", sha, head, cwd=upstream).split() == ["src/util/helpers.py"]
    assert "helper line 30 fixed" in out("show", f"{head}:src/util/helpers.py", cwd=upstream)
    default = out("symbolic-ref", "HEAD", cwd=upstream).strip()
    assert out("rev-parse", default, cwd=upstream).strip() == sha, "the default branch is untouched"
    [get, post] = api.calls
    assert get[0] == "GET" and post[0] == "POST" and "/project/_apis/git/repositories/your-app/pullrequests" in post[1]
    body = post[2]
    assert body["isDraft"] is True and body["sourceRefName"] == f"refs/heads/{branch}" and body["targetRefName"] == "refs/heads/main"
    assert "Marco approved" in body["description"] and "src/util/helpers.py:30" in body["description"]
    assert THREAD in body["description"] and "read every line" in body["description"]
    assert store.rows[THREAD]["status"] == "opened" and store.rows[THREAD]["url"] == res["url"]
    assert notes and res["url"] in notes[0] and "Marco" in notes[0]


def test_the_default_branch_and_the_mirror_s_refs_are_never_moved(world):
    src, sha, write, upstream = world
    before_up = out("for-each-ref", "refs/heads", cwd=upstream)
    before_mirror = out("for-each-ref", cwd=src.mirror_path(URL))
    res = run(world)
    after_up = out("for-each-ref", "refs/heads", cwd=upstream)
    assert set(after_up.splitlines()) - set(before_up.splitlines()) == {
        f"{out('rev-parse', 'refs/heads/' + res['branch'], cwd=upstream).strip()} commit\trefs/heads/{res['branch']}"}
    assert out("for-each-ref", cwd=src.mirror_path(URL)) == before_mirror
    assert write.pushes == [f"{out('rev-parse', 'refs/heads/' + res['branch'], cwd=upstream).strip()}:refs/heads/{res['branch']}"]


def test_one_per_run_a_second_ask_gets_the_same_link(world):
    store, api = Store(), Api()
    first = run(world, store=store, api=api)
    second = run(world, store=store, api=api, by="Someone else")
    assert second == {"status": "already", "url": first["url"], "branch": first["branch"], "opened_by": "Marco"}
    assert len([c for c in api.calls if c[0] == "POST"]) == 1


# ---- refusals ----
def test_a_patch_that_no_longer_applies_pushes_nothing_and_can_be_retried(world):
    src, sha, write, upstream = world
    store = Store()
    with pytest.raises(Refused, match="no longer applies"):
        run(world, state=state_for(sha, GOOD.replace("helper line 29", "a line that isn't there")), store=store)
    assert write.pushes == [] and THREAD not in store.rows


def test_when_the_pull_request_is_refused_the_branch_is_deleted_again(world):
    src, sha, write, upstream = world
    store = Store()
    with pytest.raises(Refused, match="HTTP 403: TF401027") as e:
        run(world, api=Api(fail_open=True), store=store)
    assert "wr1te-t0ken" not in str(e.value)
    assert out("for-each-ref", "refs/heads/opsagent", cwd=upstream) == ""
    assert len(write.pushes) == 2 and write.pushes[1].startswith(":refs/heads/opsagent/")
    assert THREAD not in store.rows


@pytest.mark.parametrize("patch, why", [
    (GOOD.replace("src/util/helpers.py", "Dockerfile"), "never proposed"),
    (GOOD.replace("src/util/helpers.py", "src/other.py"), "isn't one of the files read"),
])
def test_the_patch_is_checked_again_before_anything_is_written(world, patch, why):
    src, sha, write, _ = world
    with pytest.raises(Refused, match=why):
        run(world, state=state_for(sha, patch))
    assert write.pushes == []


def test_what_is_refused_up_front(world, monkeypatch):
    src, sha, write, _ = world
    with pytest.raises(Refused, match="who is approving"):
        run(world, by="  ")
    with pytest.raises(Refused, match="no proposed patch"):
        run(world, state=state_for(sha, patch=""))
    with pytest.raises(Refused, match="replayed sample"):
        run(world, state=state_for(sha, live=False))
    other = state_for(sha)
    other.facts.source_repo = "https://github.com/yourorg/your-app"
    with pytest.raises(Refused, match="isn't in SOURCE_GIT_HOSTS"):
        run(world, state=other)
    with pytest.raises(Refused, match="no saved run"):
        open_pr("triage/nope", "Marco", load=lambda t: None, store=Store(), read_src=src, write_src=write, api=Api().inner)
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "")
    with pytest.raises(Refused, match="OPSAGENT_OPEN_PRS"):
        run(world)
    assert write.pushes == []


def test_no_write_token_no_pull_request(world, monkeypatch):
    src, sha, _, _ = world
    monkeypatch.delenv("SOURCE_GIT_WRITE_TOKEN")
    with pytest.raises(Refused, match="SOURCE_GIT_WRITE_TOKEN"):
        open_pr(THREAD, "Marco", load=lambda t: state_for(sha), store=Store(), read_src=src)


def test_only_azure_devops_shaped_repositories():
    r = azure_repo("https://git.example.test/yourorg/project/_git/your-app")
    assert (r.base, r.name) == ("https://git.example.test/yourorg/project", "your-app")
    assert azure_repo("https://yourorg.example.test/project/_git/x.git").name == "x"
    for bad in ("https://github.com/yourorg/your-app", "http://git.example.test/o/p/_git/x",
                "https://git.example.test/o/p/_git/x/y", "https://git.example.test/_git/x"):
        with pytest.raises(Refused):
            azure_repo(bad)


def test_names_and_paths():
    s = state_for("abc12345" * 5)
    s.incident.container = "Your App/Daily PDFs!"
    b = branch_for(s, GOOD)
    assert b.startswith("opsagent/your-app-daily-pdfs-202612160930-") and b == branch_for(s, GOOD)
    assert branch_for(s, GOOD + " ") != b
    assert allowed_paths(["app src/a b.py:30 @ abc", "app lib/x.ts:4 @ default branch (compiled code mapped...)"]) == {
        "src/a b.py", "lib/x.ts"}


def test_the_token_never_shows():
    api = AzureRepos("wr1te-t0ken", send=lambda *a: (500, {"message": "boom wr1te-t0ken"}))
    assert "wr1te-t0ken" not in repr(api)
    with pytest.raises(Refused) as e:
        api.default_branch(azure_repo(URL))
    assert "wr1te-t0ken" not in str(e.value) and "[token]" in str(e.value)
    env = Sources(["git.example.test"], token="read")._env()
    assert "SOURCE_GIT_WRITE_TOKEN" not in env


def test_the_postgres_claim_is_first_come_and_a_failure_releases_it():
    dsn = os.environ.get("OPSAGENT_DB")
    if not dsn:
        pytest.skip("needs Postgres (OPSAGENT_DB)")
    import psycopg

    from opsagent.pullrequests import PostgresPRs

    schema = "t_" + uuid.uuid4().hex[:8]  # its own schema: the real table is never touched
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
        try:
            sep = "&" if "?" in dsn else "?"
            prs = PostgresPRs(f"{dsn}{sep}options=-csearch_path%3D{schema}")
            assert prs.claim(THREAD, "Marco") is None
            held = prs.claim(THREAD, "Someone else")
            assert (held["opened_by"], held["status"]) == ("Marco", "opening")
            prs.release(THREAD)
            assert prs.claim(THREAD, "Someone else") is None, "a failure can be retried"
            prs.opened(THREAD, "opsagent/x", "https://example.test/pr/1")
            prs.release(THREAD)  # an opened one is never released
            held = prs.claim(THREAD, "Marco")
            assert (held["status"], held["url"], held["opened_by"]) == ("opened", "https://example.test/pr/1", "Someone else")
        finally:
            c.execute(f"DROP SCHEMA {schema} CASCADE")


# ---- where people see it ----
def test_alerts_say_how_to_open_it_only_when_it_is_on_and_live(monkeypatch):
    result = {"patch": GOOD, "live": True, "thread": THREAD}
    assert f"open-pr --thread '{THREAD}' --by YOUR-NAME" in runs.code_lines(result)
    assert "open-pr" not in runs.code_lines({**result, "live": False})
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "")
    assert "open-pr" not in runs.code_lines(result)


def test_doctor_pull_requests_line(monkeypatch):
    monkeypatch.setenv("OPSAGENT_PROPOSE_PATCHES", "")
    assert doctor.check_pull_requests()[0] == doctor.FAIL
    monkeypatch.setenv("OPSAGENT_PROPOSE_PATCHES", "1")
    status, detail = doctor.check_pull_requests()
    assert status == doctor.OK and "set here" in detail and "wr1te" not in detail
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "")
    assert doctor.check_pull_requests()[0] == doctor.SKIP
    assert pullrequests.enabled() is False
