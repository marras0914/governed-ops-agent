"""Teams through a Workflows webhook (docs/PORTING.md phase 2). No network: the HTTP call is replaced."""

import io
import json
import urllib.error
import urllib.request

import pytest

from opsagent import notify
from opsagent.notify.requests import MemoryStore, key_for
from opsagent.notify.teams import TeamsError, TeamsWebhook, check_url

URL = ("https://prod-12.westus.logic.azure.com:443/workflows/0a1b2c/triggers/manual/paths/invoke"
       "?api-version=2016-06-01&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig=SECRETSIG123")
NEW_URL = ("https://default1a2b.3c.environment.api.powerplatform.com:443/powerautomate/automations/direct/workflows/"
           "abc/triggers/manual/paths/invoke?api-version=1&sig=SECRETSIG456")
REQUEST = {"thread": "triage/family-app/2026-12-04T10:00Z", "container": "family-app", "category": "deploy_regression",
           "evidence": ["ModuleNotFoundError: No module named 'x'", "restarted 4 times"],
           "explanation": "The new image is missing a module. See [details](https://evil.example/x) **now**",
           "action": "rollback", "reason": "The previous image ran for 3 days."}


def teams(url=URL):
    sent = []
    return TeamsWebhook(url, http=sent.append), sent


def texts(payload) -> list[str]:
    body = payload["attachments"][0]["content"]["body"]
    return ["".join(r["text"] for r in block["inlines"]) for block in body]


# ---- the URL ----

@pytest.mark.parametrize("url", [URL, NEW_URL])
def test_workflow_urls_are_accepted(url):
    assert check_url(url) == url


@pytest.mark.parametrize("url", [
    URL.replace("https://", "http://"),
    "https://hooks.example.com/workflows/abc?sig=SECRETSIG123",
    "https://prod-12.westus.logic.azure.com.evil.example/workflows?sig=SECRETSIG123",
    "https://example.webhook.office.com/webhookb2/abc",  # the retired Office 365 connector webhooks
    "not a url",
])
def test_anything_else_is_refused_without_quoting_it(url):
    with pytest.raises(ValueError) as e:
        check_url(url)
    assert "SECRETSIG" not in str(e.value) and "evil" not in str(e.value)


def test_the_object_never_shows_its_url():
    assert "SECRETSIG" not in repr(teams()[0]) and "logic.azure.com" in repr(teams()[0])


# ---- picking the channel ----

def test_teams_is_picked_by_name(monkeypatch):
    monkeypatch.setenv("OPSAGENT_NOTIFY", "teams")
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", URL)
    assert isinstance(notify.from_env(), TeamsWebhook)


def test_teams_without_a_url_is_an_error_not_silence(monkeypatch):
    monkeypatch.setenv("OPSAGENT_NOTIFY", "teams")
    with pytest.raises(ValueError, match="TEAMS_WEBHOOK_URL"):
        notify.from_env()
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", "https://hooks.example.com/x")
    with pytest.raises(ValueError, match="TEAMS_WEBHOOK_URL"):
        notify.from_env()


def test_a_webhook_url_alone_does_not_switch_telegram_off(monkeypatch):
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", URL)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    assert notify.channel() == "telegram", "the channel is only ever chosen by OPSAGENT_NOTIFY (or Telegram's token)"


# ---- the cards ----

def test_a_report_is_a_card_with_the_first_line_as_title():
    t, sent = teams()
    t.report("leo: family-app (crash loop)\n\nIt keeps exiting.\n\nSuggested: restart it.\nRead-only: nothing was changed.")
    (payload,) = sent
    assert payload["type"] == "message"
    att = payload["attachments"][0]
    assert att["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert att["content"]["type"] == "AdaptiveCard" and att["content"]["version"] == "1.4"
    assert texts(payload) == ["leo: family-app (crash loop)", "It keeps exiting.", "Suggested: restart it.",
                              "Read-only: nothing was changed."]
    assert att["content"]["body"][0]["inlines"][0]["weight"] == "Bolder"


def test_text_from_a_container_is_never_markdown():
    """Log lines and model output are TextRuns, which Teams shows as typed: no links, no formatting."""
    t, sent = teams()
    t.ask(REQUEST, MemoryStore())
    body = sent[0]["attachments"][0]["content"]["body"]
    assert {b["type"] for b in body} == {"RichTextBlock"}
    assert {r["type"] for b in body for r in b["inlines"]} == {"TextRun"}
    assert any("[details](https://evil.example/x) **now**" in s for s in texts(sent[0]))


def test_an_approval_request_says_how_to_answer_and_is_sent_once():
    t, sent = teams()
    store = MemoryStore()
    assert t.ask(REQUEST, store) is True
    lines = texts(sent[0])
    assert lines[0] == "Roll back family-app?"
    assert "deploy regression: ModuleNotFoundError: No module named 'x'; restarted 4 times" in lines
    assert f"Answer with: opsagent approve --thread {REQUEST['thread']} --decision approve|reject --by NAME" in lines
    assert f"or the API: POST /runs/{REQUEST['thread']}/approval. The first answer wins." in lines
    assert store.get(key_for(REQUEST["thread"]))["channel"] == "teams"
    assert t.ask(REQUEST, store) is False and len(sent) == 1, "asking again for the same run posts nothing"


def test_a_request_from_a_replayed_sample_says_it_is_a_test():
    t, sent = teams()
    t.ask({**REQUEST, "test": True}, MemoryStore())
    lines = texts(sent[0])
    assert lines[0] == "Test: Roll back family-app?"
    assert lines[-1].startswith("Test only: a replayed sample incident, not a real container.")
    assert sent[0]["attachments"][0]["content"]["body"][0]["inlines"][0]["color"] == "Default", "not shown as an alert"
    t.ask(REQUEST, MemoryStore())
    assert texts(sent[1])[0] == "Roll back family-app?" and not any("Test" in s for s in texts(sent[1]))


def test_a_failed_post_is_not_recorded_so_the_next_check_tries_again():
    def down(payload):
        raise TeamsError("the workflow answered 502")

    store = MemoryStore()
    with pytest.raises(TeamsError):
        TeamsWebhook(URL, http=down).ask(REQUEST, store)
    assert store.get(key_for(REQUEST["thread"])) is None


def test_long_text_is_cut_to_keep_the_card_under_the_limit():
    t, sent = teams()
    t.report("title\n\n" + "x" * 50_000)
    assert len(json.dumps(sent[0])) < 28_000 and texts(sent[0])[1].endswith("[cut]")


# ---- the HTTP call ----

def test_the_post_is_json_to_the_webhook(monkeypatch):
    seen = {}

    class Resp(io.BytesIO):
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen.update(url=req.full_url, body=json.loads(req.data), type=req.get_header("Content-type"), timeout=timeout)
        return Resp(b"")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    TeamsWebhook(URL).report("hello\n\nworld")
    assert seen["url"] == URL and seen["type"] == "application/json" and seen["body"]["type"] == "message"


@pytest.mark.parametrize("error", [
    urllib.error.HTTPError(URL, 401, "Unauthorized", {}, None),
    urllib.error.URLError(OSError("name resolution failed for " + URL)),
])
def test_errors_never_carry_the_url(monkeypatch, error):
    def urlopen(req, timeout):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(TeamsError) as e:
        TeamsWebhook(URL).report("hello")
    assert "SECRETSIG" not in str(e.value) and "logic.azure.com" not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


# ---- through the run logic, doctor and the CLI ----

def test_a_read_only_report_goes_to_teams(monkeypatch):
    from opsagent import runs

    t, sent = teams()
    monkeypatch.setattr(runs, "notifier", lambda: t)
    result = {"status": "done", "live": True, "host": "prod3", "container": "billing-api", "category": "crash_loop",
              "proposal": "restart", "explanation": "It exits on start.", "reason": "Restarts usually clear it."}
    runs.notify(result, None, None)
    assert result["notified"] == "reported, read-only (teams)"
    assert texts(sent[0])[0] == "prod3: billing-api (crash loop)"


@pytest.mark.parametrize("live", [False, True])
def test_only_a_replayed_runs_request_is_marked_as_a_test(monkeypatch, live):
    from types import SimpleNamespace

    from opsagent import runs
    from opsagent.notify import requests

    t, sent = teams()
    monkeypatch.setattr(runs, "notifier", lambda: t)
    monkeypatch.setattr(runs, "dsn", lambda: "unused")
    monkeypatch.setattr(requests, "PostgresStore", lambda dsn: MemoryStore())
    graph = SimpleNamespace(get_state=lambda cfg: SimpleNamespace(interrupts=[SimpleNamespace(value=REQUEST)]))
    runs.notify({"status": "waiting for approval", "live": live}, graph, None)
    assert texts(sent[0])[0].startswith("Test: ") is (not live)


def test_doctor_checks_the_webhook_without_calling_it(monkeypatch):
    from opsagent.doctor import check_channel
    from opsagent.notify import teams as teams_module

    monkeypatch.setattr(teams_module.TeamsWebhook, "_http", lambda self, p: pytest.fail("doctor must not post"))
    monkeypatch.setenv("OPSAGENT_NOTIFY", "teams")
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", NEW_URL)
    status, detail = check_channel()
    assert status == "ok" and "*.powerplatform.com" in detail and "SECRETSIG" not in detail
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", "http://insecure.example/x")
    assert check_channel()[0] == "FAIL"
    monkeypatch.delenv("TEAMS_WEBHOOK_URL")
    assert check_channel()[0] == "FAIL"


def test_notify_test_posts_one_card(monkeypatch, capsys):
    from opsagent import cli
    from opsagent.notify import teams as teams_module

    sent = []
    monkeypatch.setattr(teams_module.TeamsWebhook, "_http", lambda self, p: sent.append(p))
    monkeypatch.setenv("OPSAGENT_NOTIFY", "teams")
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", URL)
    assert cli.main(["notify-test"]) == 0
    assert len(sent) == 1 and texts(sent[0])[0] == "opsagent: test message"
    assert "sent (teams)" in capsys.readouterr().out


def test_notify_test_without_a_channel_fails(monkeypatch):
    from opsagent import cli

    assert cli.main(["notify-test"]) == 1
