"""Handing an incident to a Hermes agent, when a person asks for it.

A report (a read-only host's advice, an escalation) can carry an "Ask Hermes" button. A tap from an allowed person
POSTs the run's summary to a Hermes webhook route, and Hermes, a general-purpose agent with the person's projects,
picks it up from there and answers in its own chat. Nothing is sent without that tap, and nothing in this agent's
own approval path changes: Hermes gets a copy of what the person already saw, not a way to approve anything.

Settings (both .env only): HERMES_WEBHOOK_URL, the route's full URL (http(s)://host:8644/webhooks/<route>), and
HERMES_WEBHOOK_SECRET, the route's secret. Requests are signed the way Hermes' generic webhooks expect: an
X-Webhook-Timestamp header and X-Webhook-Signature-V2, the hex HMAC-SHA256 of "<timestamp>.<body>", so a captured
request can't be replayed later. Neither the URL nor the secret ever appears in an error, a log or a trace.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from typing import Callable
from urllib.parse import urlsplit

from .requests import key_for

EVENT = "ops_incident"
MAX_FIELD = 4000  # log-derived text is cut; Hermes truncates its own rendering too


class HermesError(RuntimeError):
    pass


def check_url(url: str) -> str:
    """The route URL if it looks like one (http(s), a /webhooks/<route> path); else ValueError, never quoting it."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or "/webhooks/" not in parts.path:
        raise ValueError("HERMES_WEBHOOK_URL must be the full route URL, like http://host:8644/webhooks/ops-handoff")
    return url.strip()


def handoff_key(thread: str) -> str:
    """The button's key. Not the approval request's key for the same thread, so the two can never answer each other."""
    return key_for(f"hermes:{thread}")


def _cut(value):
    if isinstance(value, str) and len(value) > MAX_FIELD:
        return value[:MAX_FIELD] + " [cut]"
    if isinstance(value, list):
        return [_cut(v) for v in value]
    return value


def payload(summary: dict, requested_by: str) -> dict:
    """What Hermes gets: the summary the person saw, the fields its prompt template names, and who asked."""
    fields = ("thread", "host", "container", "category", "evidence", "explanation", "proposal", "reason", "status")
    body = {k: _cut(summary.get(k)) for k in fields}
    body["category"] = (body["category"] or "").replace("_", " ")
    body["evidence"] = "; ".join(body["evidence"] or [])
    return {"event_type": EVENT, **body, "requested_by": requested_by}


def sign(secret: str, body: bytes, now: float | None = None) -> dict:
    ts = str(int(time.time() if now is None else now))
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Webhook-Timestamp": ts, "X-Webhook-Signature-V2": sig}


class HermesHandoff:
    def __init__(self, url: str, secret: str, http: Callable[[str, bytes, dict], None] | None = None):
        if len(secret) < 24:
            raise ValueError("HERMES_WEBHOOK_SECRET must be at least 24 characters")
        self.url, self.secret = check_url(url), secret
        self.http = http or self._http

    def __repr__(self):  # never the URL or the secret
        return "HermesHandoff()"

    @classmethod
    def from_env(cls) -> "HermesHandoff | None":
        """None unless both settings are there: the button only appears when a tap can work."""
        url, secret = os.environ.get("HERMES_WEBHOOK_URL", ""), os.environ.get("HERMES_WEBHOOK_SECRET", "")
        return cls(url, secret) if url.strip() and secret else None

    def _http(self, url: str, body: bytes, headers: dict) -> None:
        req = urllib.request.Request(url, data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status >= 300:
                    raise HermesError(f"Hermes answered {r.status}")
                answer = json.load(r)
        except urllib.error.HTTPError as e:
            raise HermesError(f"Hermes answered {e.code}") from None
        except urllib.error.URLError as e:
            raise HermesError(f"couldn't reach Hermes ({type(e.reason).__name__})") from None
        if answer.get("status") == "ignored":  # the route exists but filtered it: say so rather than claim success
            raise HermesError("Hermes ignored the handoff (check the route's events)")

    def send(self, summary: dict, requested_by: str) -> None:
        body = json.dumps(payload(summary, requested_by)).encode()
        headers = {"content-type": "application/json", "X-Request-ID": handoff_key(summary["thread"]),
                   **sign(self.secret, body)}
        self.http(self.url, body, headers)
