"""Reports and approval requests in Microsoft Teams, through a Workflows webhook.

The agent POSTs an Adaptive Card to a Teams workflow ("Post to a channel when a webhook request is received", or the
chat variant), which puts it in the channel or chat. Outbound only: no app registration, nothing listens. A webhook
has no buttons that call back, so an approval request says how to answer (the API or `opsagent approve`); taps in
Teams need the bot (OPSAGENT_NOTIFY=teamsbot, notify/teamsbot.py), which sends these same cards with buttons.

TEAMS_WEBHOOK_URL is a secret: anyone with it can post to the channel. It's .env only, it's checked to be a Microsoft
workflow URL (so incident text can't go to a mistyped host), and it never appears in an error, a log or a trace.

Everything in a card that came from a container (names, log lines, the model's explanation) is a TextRun, which
Teams shows as plain text: a log line can't turn into a link or formatting.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Callable
from urllib.parse import urlsplit

from .requests import RequestStore, key_for

# Workflows webhooks live on one of these (the newer *.environment.api.powerplatform.com, the older *.logic.azure.com).
WEBHOOK_HOSTS = (".logic.azure.com", ".powerplatform.com")
MAX_TEXT = 4000  # per paragraph; a card must stay under Teams' ~28 KB message limit
# A request from a replayed sample incident (`triage --fixture`), not a real container: marked so nobody acts on it.
TEST_TITLE = "Test: "
TEST_FOOTER = "Test only: a replayed sample incident, not a real container. Answering it changes nothing."


class TeamsError(RuntimeError):
    pass


def check_url(url: str) -> str:
    """The webhook URL, if it's an https Microsoft workflow URL; else ValueError (which never quotes the URL)."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host.endswith(WEBHOOK_HOSTS):
        raise ValueError("TEAMS_WEBHOOK_URL must be an https Teams workflow URL (on " + " or ".join(
            f"*{h}" for h in WEBHOOK_HOSTS) + "): copy it from the workflow's 'When a Teams webhook request is received' step")
    return url.strip()


def webhook_host(url: str) -> str:
    """Only the domain the webhook is on, for doctor: e.g. *.logic.azure.com. Never the URL."""
    host = (urlsplit(url).hostname or "").lower()
    return next((f"*{h}" for h in WEBHOOK_HOSTS if host.endswith(h)), "?")


def run(text: str, **style) -> dict:
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT] + " [cut]"
    return {"type": "TextRun", "text": text, **style}


def paragraph(*runs: dict, **style) -> dict:
    return {"type": "RichTextBlock", "inlines": list(runs), **style}


def card(title: str, paragraphs: list[str], footer: str = "", attention: bool = False) -> dict:
    """An Adaptive Card as the webhook expects it: a message with one card attachment."""
    body = [paragraph(run(title, weight="Bolder", size="Medium", color="Attention" if attention else "Default"))]
    for p in paragraphs:  # one block per line (a TextRun's own line breaks aren't reliably shown), space between paragraphs
        fixed, first = False, True
        for line in p.strip().split("\n"):
            if line.strip() == "```":  # a fenced block (a proposed patch): its lines in a fixed-width font, blanks kept
                fixed = not fixed
                continue
            if not (fixed or line.strip()):
                continue
            style = {"fontType": "Monospace", "size": "Small"} if fixed else {}
            body.append(paragraph(run(line if line.strip() else " ", **style), spacing="Medium" if first else "None"))
            first = False
    if footer:
        body.append(paragraph(run(footer, isSubtle=True, italic=True), spacing="Medium"))
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None,
        "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                    "version": "1.4", "msteams": {"width": "Full"}, "body": body}}]}


OPEN_PR_TITLE = "Open draft PR"


def open_pr_action(pr: dict) -> dict:
    """The Teams bot's button for a proposed patch: an approver's tap queues a draft pull request (pullrequests.py)."""
    return {"type": "Action.Execute", "title": OPEN_PR_TITLE, "verb": "openpr", "data": pr}


def report_card(text: str, pr: dict | None = None) -> dict:
    """A report is the same text Telegram gets: its first line is the title, blank lines separate paragraphs. `pr`
    (the Teams bot, for a live run with a patch) adds the Open draft PR button."""
    title, _, rest = text.strip().partition("\n")
    msg = card(title, rest.split("\n\n"), attention=title.startswith("⚠️"))  # the daily card's "needs a look"
    if pr:
        msg["attachments"][0]["content"]["actions"] = [open_pr_action(pr)]
    return msg


def code_paragraph(r: dict) -> list[str]:
    """Where the error points in the image's source (sources.py), when the run looked: [] or one paragraph."""
    lines = ([f"Code: {r['code_hint']}"] if r.get("code_hint") else []) + (
        [f"Read: {'; '.join(r['code_refs'])}"] if r.get("code_refs") else [])
    return ["\n".join(lines)] if lines else []


def patch_paragraph(r: dict) -> list[str]:
    """A proposed fix (patches.py), shown and never applied: [] or one fenced paragraph."""
    from ..patches import patch_block

    return [patch_block(r["patch"])] if r.get("patch") else []


def request_card(r: dict, buttons: dict | None = None, status: str = "", pr: dict | None = None) -> dict:
    """The approval request. `buttons` (the Teams bot: the data its Approve and Reject buttons carry) adds them, and
    says so instead of the command line; `status` (an answered request, as the bot redraws it) replaces both. `pr`
    (the Teams bot, for a live run with a patch) adds Open draft PR, which stays after the request is answered."""
    action = {"restart": "Restart", "rollback": "Roll back"}.get(r["action"], r["action"])
    t = r["thread"]
    if status:
        how = status
    elif buttons is not None:
        how = f"Approve or Reject below, or: opsagent approve --thread {t} --decision approve|reject --by NAME. The first answer wins."
    else:
        how = (f"Answer with: opsagent approve --thread {t} --decision approve|reject --by NAME\n"
               f"or the API: POST /runs/{t}/approval. The first answer wins.")
    test = bool(r.get("test"))
    msg = card(f"{TEST_TITLE if test else ''}{action} {r['container']}?",
               [f"{(r['category'] or '').replace('_', ' ')}: {'; '.join(r['evidence'])}", r["explanation"], *code_paragraph(r),
                *patch_paragraph(r), r["reason"], how],
               footer=TEST_FOOTER if test else "Nothing changes until a person approves.", attention=not (test or status))
    actions = []
    if buttons is not None and not status:
        # Adaptive Card Universal Actions: a tap reaches the bot as an adaptiveCard/action invoke (notify/teamsbot.py)
        actions = [{"type": "Action.Execute", "title": "Approve", "verb": "approve", "data": buttons, "style": "positive"},
                   {"type": "Action.Execute", "title": "Reject", "verb": "reject", "data": buttons, "style": "destructive"}]
    if pr:
        actions.append(open_pr_action(pr))
    if actions:
        msg["attachments"][0]["content"]["actions"] = actions
    return msg


class TeamsWebhook:
    name = "teams"

    def __init__(self, url: str, http: Callable[[dict], None] | None = None):
        self.url = check_url(url)
        self.http = http or self._http

    def __repr__(self):  # never the URL
        return f"TeamsWebhook({webhook_host(self.url)})"

    @classmethod
    def from_env(cls) -> "TeamsWebhook | None":
        url = os.environ.get("TEAMS_WEBHOOK_URL", "")
        return cls(url) if url.strip() else None

    def _http(self, payload: dict) -> None:
        req = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status >= 300:
                    raise TeamsError(f"the workflow answered {r.status}")
        except urllib.error.HTTPError as e:  # its str() is only "HTTP Error 4xx: reason"; build our own anyway
            raise TeamsError(f"the workflow answered {e.code}") from None
        except urllib.error.URLError as e:
            raise TeamsError(f"couldn't reach the workflow ({type(e.reason).__name__})") from None

    def post(self, payload: dict) -> None:
        self.http(payload)

    def report(self, text: str) -> None:
        self.post(report_card(text))

    def ask(self, request: dict, store: RequestStore) -> bool:
        """Post the approval request for a paused run, once. False if it was already posted. A webhook returns no
        message id, so there's nothing to update later: the row only records that it was sent."""
        key = key_for(request["thread"])
        if store.get(key):
            return False
        self.post(request_card(request))
        store.add(key, request["thread"], "webhook", key, channel=self.name)
        return True
