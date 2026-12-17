"""A proposed patch as a draft pull request, when a person says so: the one place this agent writes to a repository.

The go-ahead is a person's, one of two ways: `opsagent open-pr --thread T --by NAME` (the `pullrequest` service), or an
approver's tap on the alert's "Open draft PR" button in Teams, which only queues the request for the worker below (the
bot never holds the write token). Nothing here runs from the watcher or the API on its own, and nothing here merges,
completes or approves a pull request: a person reviews it and merges it in the repository as usual, under its branch
policies.

What happens, each step refusing on any doubt:
1. The run must be a live incident with a patch (patches.py), and its repository must be on SOURCE_GIT_HOSTS and an
   Azure DevOps repository (a URL with /_git/).
2. The patch is checked again exactly as when it was proposed: size, files (only those the error pointed to, never a
   build, dependency or configuration file) and that it applies to the image's commit.
3. The commit is built from that commit, in the repository's mirror, with git plumbing: no working tree, nothing checked
   out, built or run. Its parent is the commit the running image was built from, so the change is exactly the patch.
4. It's pushed to a new branch under opsagent/ with SOURCE_GIT_WRITE_TOKEN, a separate token (only the `pullrequest`
   service gets it) whose account should be allowed to push only under opsagent/ and denied on the main branch: the
   repository enforces that, not this code.
5. A draft pull request into the repository's default branch is opened with that token, saying what broke, what the
   patch changes, who approved it and how it was checked.

One pull request per run: the first claim in `opsagent_pull_requests` wins, a second ask gets the same link. If the
push or the request fails, the claim is released, the branch (if pushed) is deleted again, and it can be retried.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .state import TriageState

BRANCH_PREFIX = "opsagent/"
MAX_DESCRIPTION = 3900  # Azure DevOps allows 4000 characters
API_VERSION = "7.1"
HTTP_TIMEOUT = 30
PUSH_TIMEOUT = 120


def enabled() -> bool:
    return (os.environ.get("OPSAGENT_OPEN_PRS") or "").strip().lower() in ("1", "true", "yes", "on")


class Refused(RuntimeError):
    """Why no pull request was opened. Its text is safe to show: never the token, never the diff."""


@dataclass
class Repo:
    url: str  # https://host/org/project/_git/name
    base: str  # https://host/org/project: the REST API's root for this repository
    name: str


def azure_repo(url: str) -> Repo:
    """The REST root and name of an Azure DevOps repository URL (https://HOST/ORG/PROJECT/_git/NAME). Raises Refused."""
    p = urllib.parse.urlsplit(url)
    head, sep, tail = p.path.partition("/_git/")
    name = tail.strip("/").removesuffix(".git")
    if p.scheme != "https" or not sep or not name or "/" in name or not head.strip("/"):
        raise Refused("only Azure DevOps repositories (https://.../PROJECT/_git/NAME) can get a pull request for now")
    return Repo(url=url, base=f"https://{p.netloc}{head.rstrip('/')}", name=name)


def branch_for(state: TriageState, patch: str) -> str:
    """opsagent/<container>-<when>-<patch hash>: readable, and the same patch on the same run gives the same name."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", state.incident.container.lower()).strip("-.")[:40] or "container"
    when = re.sub(r"[^0-9]", "", state.incident.started)[:12] or "manual"
    return f"{BRANCH_PREFIX}{slug}-{when}-{hashlib.sha256(patch.encode()).hexdigest()[:8]}"


def allowed_paths(refs: list[str]) -> set[str]:
    """The files the run read (its code refs, "repo path:line @ rev"): the only ones a patch may change."""
    out = set()
    for ref in refs:
        _, _, rest = ref.partition(" ")
        out.add(rest.split(" @ ", 1)[0].rsplit(":", 1)[0])
    return out


def title_for(state: TriageState) -> str:
    what = state.diagnosis.category.value.replace("_", " ") if state.diagnosis else "an error"
    return f"opsagent: proposed fix for {state.incident.container} ({what})"[:200]


def description_for(state: TriageState, thread: str, by: str, rev: str, model: str) -> str:
    from .patches import MAX_FILES, MAX_LINES

    where = f" on {state.incident.host}" if state.incident.host else ""
    parts = [
        f"**Draft opened by opsagent after {by} approved the proposed patch.** Nothing merges on its own: review it, "
        "build and test it, and complete it as usual, or abandon it.",
        f"**Container:** {state.incident.container}{where}",
        f"**What happened:** {state.explanation.strip()}" if state.explanation.strip() else "",
        f"**Where in the code:** {state.code_hint.strip()}" if state.code_hint.strip() else "",
        "**Code read:** " + "; ".join(state.code_refs) if state.code_refs else "",
        f"**Built on:** {rev[:12]}, the commit the running image was built from"
        if rev != "HEAD" else "**Built on:** the default branch (the image names no commit)",
        f"**How it was checked:** written by {model or 'a model'}; kept only because it changes at most {MAX_FILES} "
        f"files and {MAX_LINES} lines, only files the error points to, no build, dependency, pipeline or configuration "
        "file, and applies cleanly to that commit. A model wrote it: read every line.",
        f"**Run:** {thread}",
    ]
    text = "\n\n".join(p for p in parts if p)
    return text if len(text) <= MAX_DESCRIPTION else text[:MAX_DESCRIPTION - 1] + "…"


# ---- the commit ----
def build_commit(src, mirror: Path, rev: str, diff: str, files, message: str, author: tuple[str, str]) -> str:
    """The patch on top of `rev` as a commit in the mirror (objects only: no ref, no working tree). Returns its id.
    Raises Refused if it doesn't apply."""
    from .sources import SourceError

    with tempfile.TemporaryDirectory(prefix="opsagent-pr-") as tmp:
        root = Path(tmp) / "tree"
        root.mkdir()
        try:
            src.git("init", "-q", cwd=root)
            for f in files:
                target = root / f.path
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "w", encoding="utf-8", newline="") as out:
                    out.write(src.git("show", f"{rev}:{f.path}", cwd=mirror))
            (Path(tmp) / "fix.diff").write_text(diff, encoding="utf-8", newline="\n")
            src.git("apply", "--ignore-whitespace", str(Path(tmp) / "fix.diff"), cwd=root)
        except SourceError:
            raise Refused("the patch no longer applies to the image's commit") from None
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        src.git("read-tree", rev, cwd=mirror, env=index)
        for f in files:
            mode = src.git("ls-tree", rev, "--", f.path, cwd=mirror).split(" ", 1)[0] or "100644"
            blob = src.git("hash-object", "-w", "--no-filters", str(root / f.path), cwd=mirror).strip()
            src.git("update-index", "--cacheinfo", f"{mode},{blob},{f.path}", cwd=mirror, env=index)
        tree = src.git("write-tree", "--missing-ok", cwd=mirror, env=index).strip()
        name, email = author
        who = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
        parent = src.git("rev-parse", f"{rev}^{{commit}}", cwd=mirror).strip()
        return src.git("commit-tree", tree, "-p", parent, "-m", message, cwd=mirror, env=who).strip()


def author_from_env() -> tuple[str, str]:
    return ((os.environ.get("OPSAGENT_GIT_AUTHOR_NAME") or "").strip() or "opsagent",
            (os.environ.get("OPSAGENT_GIT_AUTHOR_EMAIL") or "").strip() or "opsagent@localhost")


# ---- the REST calls ----
class AzureRepos:
    """The two REST calls: the repository's default branch, and a draft pull request. `send` is for tests."""

    def __init__(self, token: str, send: Callable | None = None):
        self._auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()
        self._token = token
        self.send = send or self._send

    def __repr__(self):
        return "AzureRepos(token=set)"

    def _send(self, method: str, url: str, body: dict | None) -> tuple[int, dict]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": self._auth, "Accept": "application/json", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"{}")
            except ValueError:
                return e.code, {}

    def _call(self, method: str, url: str, body: dict | None = None) -> dict:
        try:
            status, out = self.send(method, url, body)
        except Exception as e:
            raise Refused(f"the repository's API didn't answer ({type(e).__name__})") from None
        if status >= 300:
            msg = str((out or {}).get("message") or "")[:300].replace(self._token, "[token]")
            raise Refused(f"the repository's API refused it (HTTP {status}{': ' + msg if msg else ''})")
        return out or {}

    def default_branch(self, repo: Repo) -> str:
        out = self._call("GET", f"{repo.base}/_apis/git/repositories/{urllib.parse.quote(repo.name)}?api-version={API_VERSION}")
        return out.get("defaultBranch") or "refs/heads/main"

    def open_draft(self, repo: Repo, branch: str, target: str, title: str, description: str) -> str:
        out = self._call("POST", f"{repo.base}/_apis/git/repositories/{urllib.parse.quote(repo.name)}/pullrequests"
                                 f"?api-version={API_VERSION}",
                         {"sourceRefName": f"refs/heads/{branch}", "targetRefName": target, "title": title,
                          "description": description, "isDraft": True})
        web = ((out.get("repository") or {}).get("webUrl") or f"{repo.base}/_git/{repo.name}").rstrip("/")
        return f"{web}/pullrequest/{out.get('pullRequestId', '')}"


# ---- one per run ----
class PostgresPRs:
    """opsagent_pull_requests: the first claim on a run wins; a released claim (a failure) can be claimed again."""

    def __init__(self, dsn: str):
        self.dsn = dsn

    def _conn(self):
        import psycopg

        c = psycopg.connect(self.dsn, autocommit=True)
        c.execute("""CREATE TABLE IF NOT EXISTS opsagent_pull_requests (thread text PRIMARY KEY, opened_by text NOT NULL,
                     status text NOT NULL, branch text NOT NULL DEFAULT '', url text NOT NULL DEFAULT '',
                     claimed_at timestamptz NOT NULL DEFAULT now())""")
        return c

    def claim(self, thread: str, by: str) -> dict | None:
        """None when this call claimed it; else the row that's already there."""
        with self._conn() as c:
            r = c.execute("INSERT INTO opsagent_pull_requests (thread, opened_by, status) VALUES (%s, %s, 'opening') "
                          "ON CONFLICT (thread) DO NOTHING", (thread, by))
            if r.rowcount == 1:
                return None
            row = c.execute("SELECT opened_by, status, branch, url, claimed_at FROM opsagent_pull_requests WHERE thread = %s",
                            (thread,)).fetchone()
            return dict(zip(("opened_by", "status", "branch", "url", "claimed_at"), row)) if row else None

    def opened(self, thread: str, branch: str, url: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE opsagent_pull_requests SET status = 'opened', branch = %s, url = %s WHERE thread = %s",
                      (branch, url, thread))

    def release(self, thread: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM opsagent_pull_requests WHERE thread = %s AND status = 'opening'", (thread,))


# ---- the whole step ----
def open_pr(thread: str, by: str, *, load: Callable[[str], TriageState | None], store, read_src=None, write_src=None,
            api: AzureRepos | None = None, notify: Callable[[str], None] | None = None, policy=None,
            log: Callable[[str], None] = print) -> dict:
    """Open a draft pull request for a run's patch. Returns {"status": "opened"|"already", "url", "branch"}; raises
    Refused with the reason otherwise."""
    from .patches import Rejected, check
    from .rules import DEFAULT_POLICY
    from .sources import SourceError, Sources, locate

    by = (by or "").strip()
    if not by:
        raise Refused("say who is approving it (--by NAME)")
    if not enabled():
        raise Refused("draft pull requests are off (OPSAGENT_OPEN_PRS)")
    token = os.environ.get("SOURCE_GIT_WRITE_TOKEN") or ""
    if write_src is None and not token:
        raise Refused("SOURCE_GIT_WRITE_TOKEN isn't set (only the pullrequest service gets it)")
    read_src = read_src or Sources.from_env(policy or DEFAULT_POLICY)
    if read_src is None:
        raise Refused("code context is off (SOURCE_GIT_HOSTS)")
    write_src = write_src or Sources(read_src.hosts, token, read_src.root, read_src.policy)
    api = api or AzureRepos(token)

    state = load(thread)
    if state is None:
        raise Refused(f"no saved run called {thread}")
    if not state.patch:
        raise Refused(f"{thread} has no proposed patch")
    if not state.incident.live or state.facts is None:
        raise Refused(f"{thread} is a replayed sample, not a live incident")
    url, commit = locate(state.facts, policy or read_src.policy)
    if not url:
        raise Refused(f"no repository is known for {state.facts.image or 'the image'}")
    if not read_src.allowed(url):
        raise Refused("the repository's host isn't in SOURCE_GIT_HOSTS (https only)")
    repo = azure_repo(url)

    try:
        diff, files = check(state.patch, allowed_paths(state.code_refs))
    except Rejected as e:
        raise Refused(f"the patch fails its checks now: {e}") from None

    held = store.claim(thread, by)
    if held is not None:
        if held["status"] == "opened":
            return {"status": "already", "url": held["url"], "branch": held["branch"], "opened_by": held["opened_by"]}
        raise Refused(f"{held['opened_by']} started opening it at {held['claimed_at']} and it hasn't finished")

    branch, pushed = branch_for(state, diff), False
    try:
        mirror, rev = read_src.sync(url, commit)
        model = state.explained_by
        sha = build_commit(read_src, mirror, rev, diff, files,
                           f"{title_for(state)}\n\nApproved by {by}. Run: {thread}.", author_from_env())
        log(f"commit      {sha[:12]} on {rev[:12] if rev != 'HEAD' else 'the default branch'}")
        target = api.default_branch(repo)
        write_src.git("push", "--quiet", url, f"{sha}:refs/heads/{branch}", cwd=mirror, timeout=PUSH_TIMEOUT)
        pushed = True
        log(f"pushed      {branch}")
        link = api.open_draft(repo, branch, target, title_for(state), description_for(state, thread, by, rev, model))
        store.opened(thread, branch, link)
    except (Refused, SourceError) as e:
        store.release(thread)
        if pushed:
            try:
                write_src.git("push", "--quiet", url, f":refs/heads/{branch}", cwd=mirror, timeout=PUSH_TIMEOUT)
                log(f"deleted     {branch} again")
            except SourceError:
                log(f"left        {branch}: delete it by hand")
        raise Refused(str(e)) from None
    except BaseException:
        store.release(thread)
        raise
    if notify is not None:
        try:
            notify(f"{state.incident.container}: draft pull request opened after {by} approved the proposed patch. "
                   f"Review it before merging: {link}")
        except Exception:
            pass  # the pull request is open; a missed message mustn't hide that
    return {"status": "opened", "url": link, "branch": branch}


# ---- from a button: the bot queues, the worker opens ----
# The Teams bot faces the internet (through the relay), so it never holds the write token: an approver's tap on
# "Open draft PR" only records the request here, after the bot's own checks (Microsoft's token, the tenant, the
# approver list). The worker (`opsagent pr-worker`, the pullrequest service) has no inbound connection at all; it
# takes each request and runs open_pr exactly as the command line does, then says how it went in the chat channel.
class PostgresPRQueue:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _conn(self):
        import psycopg

        c = psycopg.connect(self.dsn, autocommit=True)
        c.execute("""CREATE TABLE IF NOT EXISTS opsagent_pr_requests (thread text PRIMARY KEY, requested_by text NOT NULL,
                     status text NOT NULL, detail text NOT NULL DEFAULT '', requested_at timestamptz NOT NULL DEFAULT now(),
                     updated_at timestamptz NOT NULL DEFAULT now())""")
        return c

    def request(self, thread: str, by: str) -> dict | None:
        """None when this is a new request (a refused one can be asked again); else the request that's there."""
        with self._conn() as c:
            r = c.execute("""INSERT INTO opsagent_pr_requests (thread, requested_by, status) VALUES (%s, %s, 'waiting')
                             ON CONFLICT (thread) DO UPDATE SET requested_by = EXCLUDED.requested_by, status = 'waiting',
                               detail = '', requested_at = now(), updated_at = now()
                             WHERE opsagent_pr_requests.status = 'refused'
                             RETURNING thread""", (thread, by)).fetchone()
            if r:
                return None
            row = c.execute("SELECT requested_by, status, detail FROM opsagent_pr_requests WHERE thread = %s", (thread,)).fetchone()
            return dict(zip(("requested_by", "status", "detail"), row)) if row else None

    def take(self) -> tuple[str, str] | None:
        """The oldest waiting request, marked as being worked on: (thread, requested_by)."""
        with self._conn() as c:
            r = c.execute("""UPDATE opsagent_pr_requests SET status = 'working', updated_at = now() WHERE thread = (
                               SELECT thread FROM opsagent_pr_requests WHERE status = 'waiting' ORDER BY requested_at
                               FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING thread, requested_by""").fetchone()
            return (r[0], r[1]) if r else None

    def finish(self, thread: str, status: str, detail: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE opsagent_pr_requests SET status = %s, detail = %s, updated_at = now() WHERE thread = %s",
                      (status, detail[:500], thread))

    def recover(self) -> None:
        """A worker that died mid-request leaves it 'working': back in the queue (open_pr's own claim stops doubles)."""
        with self._conn() as c:
            c.execute("UPDATE opsagent_pr_requests SET status = 'waiting' WHERE status = 'working'")


def work_once(queue, opener: Callable[[str, str], dict], notify: Callable[[str], None] | None,
              log: Callable[[str], None] = print) -> bool:
    """Handle one queued request, if there is one. True if there was."""
    item = queue.take()
    if item is None:
        return False
    thread, by = item
    say = notify or (lambda m: None)
    try:
        out = opener(thread, by)
    except Refused as e:
        queue.finish(thread, "refused", str(e))
        log(f"pr-worker: {thread}: refused: {e}")
        say(f"No draft pull request for {thread}\n\n{e}")
        return True
    except Exception as e:  # never stop the worker; say what kind of failure, never its text (it could hold a URL)
        queue.finish(thread, "refused", type(e).__name__)
        log(f"pr-worker: {thread}: failed ({type(e).__name__})")
        say(f"No draft pull request for {thread}\n\nIt failed ({type(e).__name__}); `docker compose logs pullrequest` has more.")
        return True
    queue.finish(thread, "opened", out["url"])
    log(f"pr-worker: {thread}: {out['status']} {out['url']}")
    if out["status"] == "already":
        say(f"Draft pull request for {thread} was already open (by {out['opened_by']}): {out['url']}")
    return True


def worker(every: int = 10, log=print) -> int:
    """`opsagent pr-worker`: open the draft pull requests approvers asked for with the Teams button."""
    import time

    from . import runs
    from .checkpoint import dsn

    if not enabled():
        log("pr-worker: draft pull requests are off (OPSAGENT_OPEN_PRS): nothing to do.")
        return 0
    if not os.environ.get("SOURCE_GIT_WRITE_TOKEN"):
        log("pr-worker: SOURCE_GIT_WRITE_TOKEN isn't set: it can't open anything.")
        return 2
    queue, store = PostgresPRQueue(dsn()), PostgresPRs(dsn())
    queue.recover()
    n = runs.notifier()
    notify = n.report if n else None
    log(f"pr-worker: waiting for requests (every {every} s)")
    while True:
        try:
            while work_once(queue, lambda t, by: open_pr(t, by, load=runs.load_state, store=store, notify=notify, log=log),
                            notify, log):
                pass
        except Exception as e:  # the database went away: wait and try again
            log(f"pr-worker: couldn't read the queue ({type(e).__name__})")
        time.sleep(every)


def open_pr_cli(thread: str, by: str, log=print) -> int:
    """`opsagent open-pr`: prints the link, or why there's none (exit 1)."""
    import sys

    from . import runs
    from .checkpoint import dsn

    n = runs.notifier()
    try:
        out = open_pr(thread, by, load=runs.load_state, store=PostgresPRs(dsn()), notify=n.report if n else None, log=log)
    except Refused as e:
        print(f"No pull request: {e}", file=sys.stderr)
        return 1
    if out["status"] == "already":
        log(f"already open (by {out['opened_by']}): {out['url']}")
    else:
        log(f"draft pull request: {out['url']}")
    return 0
