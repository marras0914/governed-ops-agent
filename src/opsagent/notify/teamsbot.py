"""Approvals in Microsoft Teams with buttons: a Teams bot (Azure Bot Service) that sends the same cards as the
webhook (notify/teams.py), with Approve and Reject on approval requests, and takes the taps.

How a tap gets here: Teams -> Azure Bot Service -> the bot's messaging endpoint, which is an Azure Relay hybrid
connection -> the `teamsbot` service, which holds an outbound connection to the relay (notify/relay.py). Nothing
listens on this box; the agent's API and the gateway stay internal. docs/teams-bot.md has the setup.

Every request is checked before anything in it is acted on (docs/SECURITY.md):
  - its bearer token is a Bot Framework token: signed by a key from Microsoft's published set (and endorsed for the
    activity's channel), issued by https://api.botframework.com, for this bot's app id, not expired, and its
    serviceurl claim matches the activity's serviceUrl;
  - the activity comes from this organisation's tenant (TEAMS_BOT_TENANT_ID);
  - a button tap counts only from a person in TEAMS_BOT_APPROVERS (Entra object ids); anyone else is told no;
  - the answer goes through the same first-answer claim as the API, the CLI and Telegram; a request older than
    TEAMS_BOT_MAX_AGE_HOURS (default 24) can't be answered from Teams any more;
  - "Open draft PR" (on a live run's proposed patch, with OPSAGENT_OPEN_PRS on) only queues the request: the bot never
    holds the write token, the pullrequest worker does (pullrequests.py).
Text sent to the bot is never acted on: it gets a help line.

Settings (.env only for the secrets): TEAMS_BOT_APP_ID, TEAMS_BOT_APP_SECRET, TEAMS_BOT_TENANT_ID,
TEAMS_BOT_APPROVERS, TEAMS_BOT_MAX_AGE_HOURS, and the relay's AZURE_RELAY_* (notify/relay.py).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Callable, Iterator, Protocol

from ..state import Approval
from .requests import RequestStore, key_for
from .teams import report_card, request_card

OPENID_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
ISSUER = "https://api.botframework.com"
SCOPE = "https://api.botframework.com/.default"
SKEW = 300  # seconds of clock skew allowed on a token
KEYS_TTL = 24 * 3600  # Microsoft's signing keys are re-read at least daily
KEYS_MIN_REFRESH = 300  # and an unknown key id triggers at most one re-read per five minutes
MAX_BODY = 256 * 1024
DEFAULT_MAX_AGE_HOURS = 24
# Where the Bot Connector service lives: a serviceUrl anywhere else is never stored or called with our token.
SERVICE_HOSTS = ("smba.trafficmanager.net", ".botframework.com", ".teams.microsoft.com")
SETTINGS = ("TEAMS_BOT_APP_ID", "TEAMS_BOT_APP_SECRET", "TEAMS_BOT_TENANT_ID")
HELP = ("I post the ops agent's approval requests and reports. Answer a request with its Approve or Reject buttons. "
        "I don't act on messages.")


class TeamsBotError(RuntimeError):
    pass


class AuthError(Exception):
    """A request that isn't from the Bot Connector service for this bot and tenant: answered 401, never acted on."""


class EndorsementError(AuthError):
    """A valid key that isn't endorsed for the activity's channel: answered 403, as the Bot Connector docs ask."""


def http_json(method: str, url: str, body: dict | None = None, headers: dict | None = None, form: bool = False,
              timeout: int = 15) -> dict:
    """One HTTPS call. Errors carry only the status or the kind of failure: never a token, a secret or a body."""
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
        hdrs["content-type"] = "application/x-www-form-urlencoded" if form else "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise TeamsBotError(f"{method} {urllib.parse.urlsplit(url).hostname} answered {e.code}") from None
    except urllib.error.URLError as e:
        raise TeamsBotError(f"couldn't reach {urllib.parse.urlsplit(url).hostname} ({type(e.reason).__name__})") from None
    return json.loads(raw) if raw.strip() else {}


def check_service_url(url: str) -> str:
    """The activity's serviceUrl, if it's https on the Bot Connector service's hosts; else TeamsBotError."""
    parts = urllib.parse.urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == h or (h.startswith(".") and host.endswith(h)) for h in SERVICE_HOSTS):
        raise TeamsBotError("the activity's serviceUrl isn't on the Bot Connector service's hosts")
    return url if url.endswith("/") else url + "/"


def tenant_of(activity: dict) -> str:
    return ((activity.get("channelData") or {}).get("tenant") or {}).get("id") or \
        (activity.get("conversation") or {}).get("tenantId") or ""


class BotAuth:
    """Checks the bearer token on a request from the Bot Connector service (Bot Framework authentication)."""

    def __init__(self, app_id: str, tenant_id: str, fetch: Callable[[str], dict] | None = None,
                 clock: Callable[[], float] = time.time):
        self.app_id, self.tenant_id = app_id, tenant_id
        self.fetch = fetch or (lambda url: http_json("GET", url))
        self.clock = clock
        self._keys: dict[str, dict] = {}
        self._read_at = 0.0

    def _load(self) -> None:
        meta = self.fetch(OPENID_URL)
        jwks = self.fetch(meta["jwks_uri"])
        self._keys = {k["kid"]: k for k in jwks.get("keys", []) if k.get("kid")}
        self._read_at = self.clock()

    def key(self, kid: str) -> dict:
        age = self.clock() - self._read_at
        if not self._keys or age > KEYS_TTL or (kid not in self._keys and age > KEYS_MIN_REFRESH):
            self._load()
        if kid not in self._keys:
            raise AuthError("unknown signing key")
        return self._keys[kid]

    def check(self, authorization: str, activity: dict) -> dict:
        import jwt

        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise AuthError("no bearer token")
        try:
            kid = jwt.get_unverified_header(token).get("kid", "")
        except jwt.PyJWTError:
            raise AuthError("not a token") from None
        jwk = self.key(kid)
        endorsements = jwk.get("endorsements")
        if endorsements is not None and activity.get("channelId") not in endorsements:
            raise EndorsementError("the signing key isn't endorsed for this channel")
        try:
            claims = jwt.decode(token, jwt.PyJWK(jwk).key, algorithms=["RS256"], audience=self.app_id, issuer=ISSUER,
                                leeway=SKEW, options={"require": ["exp", "iss", "aud"]})
        except jwt.PyJWTError as e:
            raise AuthError(type(e).__name__) from None
        service = claims.get("serviceurl") or claims.get("serviceUrl")
        if not service or service.rstrip("/") != (activity.get("serviceUrl") or "").rstrip("/"):
            raise AuthError("the token's serviceurl doesn't match the activity")
        if tenant_of(activity) != self.tenant_id:
            raise AuthError("another tenant")
        return claims


class Connector:
    """Sending as the bot: an app token (client credentials, this tenant) and the Bot Connector REST API."""

    def __init__(self, app_id: str, secret: str, tenant_id: str, http: Callable[..., dict] | None = None,
                 clock: Callable[[], float] = time.time):
        self.app_id, self._secret, self.tenant_id = app_id, secret, tenant_id
        self.http = http or http_json
        self.clock = clock
        self._token, self._expires = "", 0.0

    def __repr__(self):  # never the secret or the token
        return f"Connector(app {self.app_id[:8]}...)"

    def token(self) -> str:
        if self._token and self.clock() < self._expires:
            return self._token
        r = self.http("POST", f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token",
                      {"grant_type": "client_credentials", "client_id": self.app_id, "client_secret": self._secret,
                       "scope": SCOPE}, form=True)
        self._token = r["access_token"]
        self._expires = self.clock() + int(r.get("expires_in", 3600)) - 300
        return self._token

    def send(self, service_url: str, conversation_id: str, activity: dict) -> str:
        url = f"{check_service_url(service_url)}v3/conversations/{urllib.parse.quote(conversation_id, safe='')}/activities"
        return self.http("POST", url, activity, {"authorization": f"Bearer {self.token()}"}).get("id", "")

    def update(self, service_url: str, conversation_id: str, activity_id: str, activity: dict) -> None:
        url = (f"{check_service_url(service_url)}v3/conversations/{urllib.parse.quote(conversation_id, safe='')}"
               f"/activities/{urllib.parse.quote(activity_id, safe='')}")
        self.http("PUT", url, {**activity, "id": activity_id}, {"authorization": f"Bearer {self.token()}"})


class BotState(Protocol):
    def get(self, key: str) -> dict | None: ...
    def put(self, key: str, value: dict) -> None: ...


class MemoryBotState:
    """For tests."""

    def __init__(self):
        self.rows: dict[str, dict] = {}

    def get(self, key):
        return self.rows.get(key)

    def put(self, key, value):
        self.rows[key] = {**value, "updated_at": datetime.now(UTC)}


class PostgresBotState:
    """Where the bot posts (the conversation it was installed in) and when the relay last checked in."""

    def __init__(self, dsn: str):
        import psycopg

        self.conn = psycopg.connect(dsn, autocommit=True)
        self.conn.execute("""CREATE TABLE IF NOT EXISTS opsagent_teamsbot (key text PRIMARY KEY, value text NOT NULL,
                             updated_at timestamptz NOT NULL DEFAULT now())""")

    def get(self, key):
        r = self.conn.execute("SELECT value, updated_at FROM opsagent_teamsbot WHERE key = %s", (key,)).fetchone()
        return {**json.loads(r[0]), "updated_at": r[1]} if r else None

    def put(self, key, value):
        self.conn.execute("INSERT INTO opsagent_teamsbot (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE "
                          "SET value = EXCLUDED.value, updated_at = now()", (key, json.dumps(value)))


def approvers_from_env() -> set[str]:
    return {x.strip().lower() for x in os.environ.get("TEAMS_BOT_APPROVERS", "").split(",") if x.strip()}


def missing_settings() -> list[str]:
    return [n for n in SETTINGS if not os.environ.get(n, "").strip()]


class TeamsBot:
    """The notifier: reports and approval requests, posted as the bot into the conversation it was installed in."""

    name = "teamsbot"

    def __init__(self, connector: Connector, state: Callable[[], BotState]):
        self.connector = connector
        self._state_factory, self._state = state, None

    def __repr__(self):
        return f"TeamsBot({self.connector!r})"

    @classmethod
    def from_env(cls) -> "TeamsBot":
        """ValueError naming (never showing) the settings that are missing."""
        if missing := missing_settings():
            raise ValueError(f"OPSAGENT_NOTIFY=teamsbot but {', '.join(missing)} isn't set")
        from ..checkpoint import dsn

        if not dsn():
            raise ValueError("OPSAGENT_NOTIFY=teamsbot needs OPSAGENT_DB: the bot remembers its conversation there")
        e = os.environ
        return cls(Connector(e["TEAMS_BOT_APP_ID"].strip(), e["TEAMS_BOT_APP_SECRET"].strip(), e["TEAMS_BOT_TENANT_ID"].strip()),
                   lambda: PostgresBotState(dsn()))

    @property
    def state(self) -> BotState:
        if self._state is None:
            self._state = self._state_factory()
        return self._state

    def conversation(self) -> dict:
        ref = self.state.get("conversation")
        if not ref:
            raise TeamsBotError("the bot isn't installed in a team yet: add it to the channel (docs/teams-bot.md)")
        return ref

    def remember(self, activity: dict) -> None:
        conv = activity.get("conversation") or {}
        team = ((activity.get("channelData") or {}).get("team") or {}).get("name", "")
        self.state.put("conversation", {"service_url": check_service_url(activity.get("serviceUrl", "")),
                                        "conversation_id": conv["id"], "tenant_id": tenant_of(activity), "team": team})

    def report(self, text: str, pr_thread: str | None = None) -> None:
        """A report; `pr_thread` (a live run with a proposed patch) adds Open draft PR when draft PRs are on."""
        ref = self.conversation()
        pr = {"thread": pr_thread} if pr_thread and prs_on() else None
        self.connector.send(ref["service_url"], ref["conversation_id"], report_card(text, pr=pr))

    def ask(self, request: dict, store: RequestStore) -> bool:
        """Post the approval request for a paused run, once. False if it was already posted."""
        key = key_for(request["thread"])
        if store.get(key):
            return False
        ref = self.conversation()
        msg_id = self.connector.send(ref["service_url"], ref["conversation_id"],
                                     request_card(request, buttons={"key": key, "thread": request["thread"]},
                                                  pr=pr_button(request)))
        store.add(key, request["thread"], ref["conversation_id"], msg_id, channel=self.name)
        return True


def prs_on() -> bool:
    from ..pullrequests import enabled

    return enabled()


def pr_button(request: dict) -> dict | None:
    """Open draft PR's data for an approval request with a proposed patch, on a live run, when draft PRs are on."""
    return {"thread": request["thread"]} if request.get("patch") and not request.get("test") and prs_on() else None


def request_from_summary(s: dict | None, thread: str) -> dict:
    """A saved run's summary in the shape request_card takes, to redraw an answered card."""
    if not s:
        return {"thread": thread, "container": thread, "category": "", "evidence": [], "explanation": "",
                "action": "answer", "reason": ""}
    return {"thread": thread, "container": s["container"], "category": s.get("category") or "",
            "evidence": s.get("evidence") or [], "explanation": s.get("explanation") or "", "action": s.get("proposal") or "",
            "reason": s.get("reason") or "", "code_hint": s.get("code_hint"), "code_refs": s.get("code_refs"),
            "patch": s.get("patch"), "test": not s.get("live", True)}


def card_reply(payload: dict) -> dict:
    return {"statusCode": 200, "type": "application/vnd.microsoft.card.adaptive", "value": payload["attachments"][0]["content"]}


def message_reply(text: str) -> dict:
    return {"statusCode": 200, "type": "application/vnd.microsoft.activity.message", "value": text}


def background(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True).start()


class Handler:
    """What the relay hands a request to: checks it, then handles one Bot Framework activity."""

    def __init__(self, bot: TeamsBot, auth: BotAuth, store: RequestStore,
                 begin: Callable[[str, Approval], Iterator], lookup: Callable[[str], dict | None],
                 approvers: set[str], max_age_hours: float = DEFAULT_MAX_AGE_HOURS, relay_path: str = "",
                 log: Callable[[str], None] = print, run: Callable[[Callable[[], None]], None] = background,
                 pr_queue=None):
        self.bot, self.auth, self.store, self.begin, self.lookup = bot, auth, store, begin, lookup
        self.pr_queue = pr_queue  # pullrequests.PostgresPRQueue when draft PRs are on: a tap only queues a request
        self.approvers = {a.lower() for a in approvers}
        self.max_age = timedelta(hours=max_age_hours)
        self.paths = {"/api/messages"} | ({f"/{relay_path.strip('/')}/api/messages"} if relay_path.strip("/") else set())
        self.log, self.run = log, run

    def http(self, method: str, target: str, headers: dict, body: bytes) -> tuple[int, bytes]:
        """One HTTP request from the relay. Only POST /api/messages; everything else is 404."""
        path = urllib.parse.urlsplit(target).path
        if method.upper() != "POST" or path not in self.paths:
            return 404, b""
        if len(body) > MAX_BODY:
            return 413, b""
        try:
            activity = json.loads(body)
            if not isinstance(activity, dict):
                raise ValueError
        except ValueError:
            return 400, b""
        auth = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
        try:
            self.auth.check(auth, activity)
        except AuthError as e:
            self.log(f"teamsbot: refused a request ({e})")
            return (403 if isinstance(e, EndorsementError) else 401), b""
        except TeamsBotError as e:  # Microsoft's keys couldn't be read: refuse, don't guess
            self.log(f"teamsbot: couldn't check a request ({e})")
            return 503, b""
        try:
            reply = self.dispatch(activity)
        except Exception as e:  # never a stack trace (or anything from the request) back to the caller
            self.log(f"teamsbot: couldn't handle a {activity.get('type')} ({type(e).__name__}: {e})")
            return 500, b""
        return 200, json.dumps(reply).encode() if reply is not None else b""

    def dispatch(self, activity: dict) -> dict | None:
        kind = activity.get("type")
        if kind == "invoke" and activity.get("name") == "adaptiveCard/action":
            return self.action(activity)
        if kind in ("conversationUpdate", "installationUpdate"):
            added = activity.get("action") == "add" or any(
                m.get("id") == (activity.get("recipient") or {}).get("id") for m in activity.get("membersAdded") or [])
            if added and (activity.get("conversation") or {}).get("id"):
                self.bot.remember(activity)
                self.log("teamsbot: installed; requests and reports go to this conversation now")
            return None
        if kind == "message":
            conv = (activity.get("conversation") or {}).get("id")
            if conv:
                service = activity.get("serviceUrl", "")
                self.run(lambda: self.bot.connector.send(service, conv, {"type": "message", "text": HELP,
                                                                          "replyToId": activity.get("id")}))
            return None
        return None

    def action(self, activity: dict) -> dict:
        act = (activity.get("value") or {}).get("action") or {}
        verb, data = act.get("verb"), act.get("data") or {}
        user = activity.get("from") or {}
        aad = (user.get("aadObjectId") or "").lower()
        if not aad or aad not in self.approvers:
            self.log("teamsbot: refused a tap from someone not in TEAMS_BOT_APPROVERS")
            return message_reply("You're not on this bot's approver list, so nothing changed.")
        if verb == "openpr":
            return self.open_pr(data, user, aad)
        key = str(data.get("key", ""))
        row = self.store.get(key)
        if verb not in ("approve", "reject") or not row or row["channel"] != self.bot.name or row["thread"] != data.get("thread"):
            return message_reply("That request isn't known.")
        thread = row["thread"]
        request = request_from_summary(self.lookup(thread), thread)
        created = row.get("created_at")
        if row["status"] == "waiting" and created and datetime.now(UTC) - created > self.max_age:
            return message_reply(f"This request is older than {self.max_age.total_seconds() / 3600:g} hours, so it can't be "
                                 f"answered from Teams. If it still matters: opsagent approve --thread {thread} ...")
        decision = verb
        if not self.store.close(key, decision):
            return card_reply(request_card(request, status="Already answered.", pr=pr_button(request)))
        who = f"{(user.get('name') or 'someone')[:40]} ({aad})"
        approval = Approval(decision=decision, by=who, reason="" if decision == "approve" else "Rejected in Teams.")
        try:
            events = self.begin(thread, approval)  # checks and claims now; the run itself goes on below
        except LookupError:
            return card_reply(request_card(request, status="Already answered elsewhere.", pr=pr_button(request)))
        when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        done = f"{'Approved' if decision == 'approve' else 'Rejected'} by {user.get('name') or 'someone'} at {when}."
        self.log(f"teamsbot: {decision} {thread}")
        reply_to = activity.get("replyToId") or row["message_id"]
        service, conv = activity.get("serviceUrl", ""), row["chat_id"]

        def finish():
            outcome = "?"
            try:
                last = None
                for last in events:
                    pass
                outcome = (getattr(last, "summary", None) or {}).get("outcome") or "done"
            except Exception as e:
                outcome = f"the run stopped ({type(e).__name__})"
            self.log(f"teamsbot: {thread}: {outcome}")
            try:
                self.bot.connector.update(service, conv, reply_to,
                                          request_card(request, status=f"{done} {outcome}", pr=pr_button(request)))
            except Exception as e:
                self.log(f"teamsbot: couldn't update the card ({type(e).__name__}: {e})")

        self.run(finish)
        return card_reply(request_card(request, status=f"{done} Carrying it out; this card updates when it's done.",
                                       pr=pr_button(request)))

    def open_pr(self, data: dict, user: dict, aad: str) -> dict:
        """An approver tapped Open draft PR: queue the request for the worker (pullrequests.py), which holds the write
        token and posts the link. The card stays as it is; a second tap is told the request is already there."""
        if self.pr_queue is None or not prs_on():
            return message_reply("Draft pull requests are off on the agent (OPSAGENT_OPEN_PRS), so nothing was opened.")
        thread = str(data.get("thread", ""))[:300]
        s = self.lookup(thread) if thread else None
        if not s or not s.get("patch") or not s.get("live"):
            return message_reply("That run has no proposed patch to open, so nothing was opened.")
        who = f"{(user.get('name') or 'someone')[:40]} ({aad})"
        held = self.pr_queue.request(thread, who)
        if held is None:
            self.log(f"teamsbot: draft PR requested for {thread}")
            return message_reply("Draft pull request requested. The link will be posted here in about a minute; it "
                                 "opens as a draft and nothing merges on its own.")
        if held["status"] == "opened":
            return message_reply(f"It's already open: {held['detail']}")
        return message_reply(f"It's already been asked for by {held['requested_by'].split(' (')[0]} and is on its way.")
