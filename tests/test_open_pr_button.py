"""The Teams bot's "Open draft PR" button: shown only for a live run's proposed patch with draft PRs on; a tap from an
approver only queues the request (the bot never holds the write token); the worker opens it and says how it went."""

import os
import uuid

import pytest

from opsagent import pullrequests, runs
from opsagent.notify.requests import key_for
from opsagent.notify.teams import report_card, request_card
from opsagent.pullrequests import Refused, work_once

from test_teamsbot import APPROVER, REQUEST, STRANGER, SUMMARY, Rig, activity

PATCH = "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,1 +1,1 @@\n-x\n+y\n"
THREAD = REQUEST["thread"]


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "1")


class Queue:
    def __init__(self):
        self.rows = {}

    def request(self, thread, by):
        row = self.rows.get(thread)
        if row and row["status"] != "refused":
            return dict(row)
        self.rows[thread] = {"requested_by": by, "status": "waiting", "detail": ""}
        return None

    def take(self):
        for t, r in self.rows.items():
            if r["status"] == "waiting":
                r["status"] = "working"
                return t, r["requested_by"]
        return None

    def finish(self, thread, status, detail):
        self.rows[thread].update(status=status, detail=detail)


def actions(msg):
    return [(a["title"], a["verb"]) for a in msg["attachments"][0]["content"].get("actions", [])]


def rig_with(summary=None, queue=None):
    rig = Rig(lookup=lambda t: summary if summary is not None else {**SUMMARY, "patch": PATCH})
    rig.handler.pr_queue = Queue() if queue is None else queue
    rig.install()
    return rig


def pr_tap(rig, who=APPROVER, thread=THREAD):
    return rig.post(activity(type="invoke", name="adaptiveCard/action", replyToId="msg-1",
                             **{"from": {"name": "Pat", "aadObjectId": who}},
                             value={"action": {"type": "Action.Execute", "verb": "openpr", "data": {"thread": thread}}}))


# ---- where the button appears ----
def test_the_button_is_on_cards_with_a_patch_and_stays_after_the_answer():
    assert actions(report_card("t\n\nbody", pr={"thread": THREAD})) == [("Open draft PR", "openpr")]
    assert actions(report_card("t\n\nbody")) == []
    req = request_card({**REQUEST, "patch": PATCH}, buttons={"key": "k", "thread": THREAD}, pr={"thread": THREAD})
    assert [v for _, v in actions(req)] == ["approve", "reject", "openpr"]
    answered = request_card({**REQUEST, "patch": PATCH}, status="Approved by Pat.", pr={"thread": THREAD})
    assert [v for _, v in actions(answered)] == ["openpr"]


def test_the_bot_adds_it_only_for_live_patches_with_draft_prs_on(monkeypatch):
    rig = rig_with()
    rig.bot.ask({**REQUEST, "patch": PATCH}, rig.store)
    rig.bot.ask({**REQUEST, "thread": "triage/x/2", "patch": PATCH, "test": True}, rig.store)
    rig.bot.ask({**REQUEST, "thread": "triage/x/3"}, rig.store)
    rig.bot.report("x: needs a person\n\nbody", pr_thread=THREAD)
    sent = [c[2] for c in rig.http.calls if c[1].endswith("/activities")]
    assert [("openpr" in [v for _, v in actions(m)]) for m in sent] == [True, False, False, True]
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "")
    rig.bot.report("x: needs a person\n\nbody", pr_thread=THREAD)
    assert actions([c[2] for c in rig.http.calls if c[1].endswith("/activities")][-1]) == []


def test_reports_get_the_thread_only_on_the_teams_bot_and_only_with_a_patch():
    class Bot:
        name = "teamsbot"

        def __init__(self):
            self.calls = []

        def report(self, text, pr_thread=None):
            self.calls.append(pr_thread)

    class Plain:
        name = "teams"

        def __init__(self):
            self.calls = []

        def report(self, text):
            self.calls.append(text)

    b, p = Bot(), Plain()
    runs._report(b, "t", THREAD, pr=True)
    runs._report(b, "t", THREAD, pr=False)
    runs._report(p, "t", THREAD, pr=True)
    assert b.calls == [THREAD, None] and p.calls == ["t"]


# ---- the tap ----
def test_an_approvers_tap_only_queues_the_request():
    rig = rig_with()
    status, reply = pr_tap(rig)
    assert status == 200 and "requested" in reply["value"]
    assert rig.handler.pr_queue.rows[THREAD]["status"] == "waiting"
    assert APPROVER in rig.handler.pr_queue.rows[THREAD]["requested_by"]
    assert not rig.begun, "nothing else happens: no run is answered"
    assert any("draft PR requested" in m for m in rig.logs)
    status, reply = pr_tap(rig)
    assert "already been asked for by Pat" in reply["value"]


def test_a_stranger_or_a_run_without_a_live_patch_queues_nothing():
    rig = rig_with()
    _, reply = pr_tap(rig, who=STRANGER)
    assert "approver list" in reply["value"] and not rig.handler.pr_queue.rows
    for summary in ({**SUMMARY}, {**SUMMARY, "patch": PATCH, "live": False}):
        rig = rig_with(summary=summary)
        _, reply = pr_tap(rig)
        assert "no proposed patch" in reply["value"] and not rig.handler.pr_queue.rows
    rig = rig_with(summary={})
    _, reply = pr_tap(rig, thread="")
    assert "no proposed patch" in reply["value"]


def test_with_draft_prs_off_the_tap_says_so(monkeypatch):
    rig = rig_with()
    rig.handler.pr_queue = None
    _, reply = pr_tap(rig)
    assert "off" in reply["value"]
    rig = rig_with()
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "")
    _, reply = pr_tap(rig)
    assert "off" in reply["value"] and not rig.handler.pr_queue.rows


def test_an_already_open_one_gives_its_link():
    q = Queue()
    q.rows[THREAD] = {"requested_by": "Pat (x)", "status": "opened", "detail": "https://example.test/pr/7"}
    _, reply = pr_tap(rig_with(queue=q))
    assert "https://example.test/pr/7" in reply["value"]


def test_answering_a_request_keeps_the_button_on_the_redrawn_card():
    rig = rig_with()
    req = {**REQUEST, "patch": PATCH}
    rig.bot.ask(req, rig.store)
    rig.handler.lookup = lambda t: {**SUMMARY, "patch": PATCH}
    _, reply = rig.tap(key=key_for(THREAD))
    assert [a["verb"] for a in reply["value"]["actions"]] == ["openpr"]


# ---- the worker ----
def test_the_worker_opens_each_request_and_reports_refusals():
    q, said = Queue(), []
    q.request("t/1", "Pat (a)")
    q.request("t/2", "Pat (a)")
    q.request("t/3", "Pat (a)")

    def opener(thread, by):
        if thread == "t/2":
            raise Refused("the patch no longer applies to the image's commit")
        if thread == "t/3":
            raise RuntimeError("https://secret.example/?token=abc")
        return {"status": "opened", "url": "https://example.test/pr/1", "branch": "opsagent/x"}

    while work_once(q, opener, said.append, log=lambda m: None):
        pass
    assert q.rows["t/1"] == {"requested_by": "Pat (a)", "status": "opened", "detail": "https://example.test/pr/1"}
    assert q.rows["t/2"]["status"] == "refused" and "no longer applies" in q.rows["t/2"]["detail"]
    assert q.rows["t/3"]["detail"] == "RuntimeError"
    assert len(said) == 2 and "no longer applies" in said[0] and "secret" not in said[1]
    assert q.request("t/2", "Pat (a)") is None, "a refused one can be asked for again"
    assert work_once(Queue(), opener, said.append) is False


def test_the_worker_stays_off_without_its_setting_or_token(monkeypatch):
    logs = []
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "")
    assert pullrequests.worker(log=logs.append) == 0 and "off" in logs[-1]
    monkeypatch.setenv("OPSAGENT_OPEN_PRS", "1")
    assert pullrequests.worker(log=logs.append) == 2 and "SOURCE_GIT_WRITE_TOKEN" in logs[-1]


def test_the_postgres_queue():
    dsn = os.environ.get("OPSAGENT_DB")
    if not dsn:
        pytest.skip("needs Postgres (OPSAGENT_DB)")
    import psycopg

    from opsagent.pullrequests import PostgresPRQueue

    schema = "t_" + uuid.uuid4().hex[:8]
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
        try:
            sep = "&" if "?" in dsn else "?"
            q = PostgresPRQueue(f"{dsn}{sep}options=-csearch_path%3D{schema}")
            assert q.request("t/1", "Pat (a)") is None
            assert q.request("t/1", "Sam (b)")["requested_by"] == "Pat (a)"
            assert q.take() == ("t/1", "Pat (a)") and q.take() is None
            q.recover()
            assert q.take() == ("t/1", "Pat (a)")
            q.finish("t/1", "refused", "nope")
            assert q.request("t/1", "Sam (b)") is None, "a refused one can be asked for again"
            assert q.take() == ("t/1", "Sam (b)")
            q.finish("t/1", "opened", "https://example.test/pr/1")
            held = q.request("t/1", "Pat (a)")
            assert (held["status"], held["detail"]) == ("opened", "https://example.test/pr/1")
        finally:
            c.execute(f"DROP SCHEMA {schema} CASCADE")
