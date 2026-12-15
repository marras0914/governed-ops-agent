"""The Teams bot (notify/teamsbot.py): token checks, the approver list, answering, and posting. No network: Microsoft's
keys are a locally made RSA key, and every HTTP call is replaced."""

import json
import time
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from opsagent import notify
from opsagent.events import Done
from opsagent.notify.requests import MemoryStore, key_for
from opsagent.notify.teamsbot import (OPENID_URL, AuthError, BotAuth, Connector, Handler, MemoryBotState, TeamsBot,
                                      TeamsBotError, check_service_url)

APP, TENANT, OTHER_TENANT = "11111111-2222-3333-4444-555555555555", "tenant-aaaa", "tenant-bbbb"
SERVICE = "https://smba.trafficmanager.net/amer/"
APPROVER, STRANGER = "aad-approver-1", "aad-stranger-9"
SECRET = "APP-SECRET-xyz123"
REQUEST = {"thread": "triage/your-app/2026-12-15T10:00Z", "container": "your-app", "category": "deploy_regression",
           "evidence": ["ModuleNotFoundError: No module named 'x'"], "explanation": "The new image is missing a module.",
           "action": "rollback", "reason": "The previous image ran for 3 days."}
SUMMARY = {"container": "your-app", "category": "deploy_regression", "evidence": REQUEST["evidence"],
           "explanation": REQUEST["explanation"], "proposal": "rollback", "reason": REQUEST["reason"], "live": True}


def keypair():
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k, json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key()))


KEY, JWK = keypair()
OTHER_KEY, _ = keypair()


def fetcher(jwk=None, kid="k1", calls=None):
    keys = {"keys": [{**(jwk or JWK), "kid": kid, "endorsements": ["msteams"]}]}

    def fetch(url):
        if calls is not None:
            calls.append(url)
        return {"jwks_uri": "https://login.botframework.com/v1/.well-known/keys"} if url == OPENID_URL else keys
    return fetch


def token(key=KEY, kid="k1", **over):
    now = int(time.time())
    claims = {"iss": "https://api.botframework.com", "aud": APP, "exp": now + 600, "nbf": now - 10, "serviceurl": SERVICE,
              **over}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def activity(**over):
    return {"type": "message", "channelId": "msteams", "serviceUrl": SERVICE, "id": "act-1",
            "conversation": {"id": "19:chan@thread.tacv2"}, "channelData": {"tenant": {"id": TENANT}},
            "from": {"name": "Pat", "aadObjectId": APPROVER}, "recipient": {"id": "28:bot"}, **over}


# ---- the token ----

def test_a_good_token_is_accepted():
    assert BotAuth(APP, TENANT, fetch=fetcher()).check(f"Bearer {token()}", activity())["aud"] == APP


@pytest.mark.parametrize("auth,act", [
    (f"Bearer {token(key=OTHER_KEY)}", activity()),                                  # bad signature
    (f"Bearer {token(aud='someone-else')}", activity()),                             # another bot's token
    (f"Bearer {token(iss='https://evil.example')}", activity()),                     # wrong issuer
    (f"Bearer {token(exp=int(time.time()) - 3600)}", activity()),                    # expired
    (f"Bearer {token(serviceurl='https://smba.trafficmanager.net/emea/')}", activity()),  # serviceurl mismatch
    (f"Bearer {token()}", activity(channelData={"tenant": {"id": OTHER_TENANT}})),  # another organisation
    (f"Bearer {token()}", activity(channelId="webchat")),                            # key not endorsed for the channel
    (f"Bearer {token(kid='unknown')}", activity()),                                  # not one of Microsoft's keys
    (token(), activity()),                                                           # no Bearer scheme
    ("Bearer not-a-token", activity()),
    ("", activity()),
])
def test_anything_else_is_refused(auth, act):
    with pytest.raises(AuthError):
        BotAuth(APP, TENANT, fetch=fetcher()).check(auth, act)


def test_a_key_not_endorsed_for_the_channel_is_its_own_refusal_answered_403():
    from opsagent.notify.teamsbot import EndorsementError
    with pytest.raises(EndorsementError):
        BotAuth(APP, TENANT, fetch=fetcher()).check(f"Bearer {token()}", activity(channelId="webchat"))


def test_the_service_url_claim_is_read_as_the_docs_spell_it_too():
    claims = {"serviceurl": None, "serviceUrl": SERVICE}
    BotAuth(APP, TENANT, fetch=fetcher()).check(f"Bearer {token(**claims)}", activity())


def test_keys_are_cached_and_an_unknown_kid_rereads_them_at_most_every_five_minutes():
    calls, clock = [], [1000.0]
    auth = BotAuth(APP, TENANT, fetch=fetcher(calls=calls), clock=lambda: clock[0])
    auth.check(f"Bearer {token()}", activity())
    auth.check(f"Bearer {token()}", activity())
    assert len(calls) == 2  # metadata + keys, once
    with pytest.raises(AuthError):
        auth.check(f"Bearer {token(kid='new')}", activity())
    assert len(calls) == 2  # too soon to re-read
    clock[0] += 400
    with pytest.raises(AuthError):
        auth.check(f"Bearer {token(kid='new')}", activity())
    assert len(calls) == 4


# ---- sending ----

class FakeHttp:
    def __init__(self):
        self.calls, self.n = [], 0

    def __call__(self, method, url, body=None, headers=None, form=False):
        self.calls.append((method, url, body, headers or {}, form))
        if "login.microsoftonline.com" in url:
            return {"access_token": "APP-TOKEN-1", "expires_in": 3600}
        self.n += 1
        return {"id": f"msg-{self.n}"}


def connector(http=None):
    return Connector(APP, SECRET, TENANT, http=http or FakeHttp())


def test_the_app_token_is_fetched_once_and_activities_go_to_the_connector():
    http = FakeHttp()
    c = connector(http)
    assert c.send(SERVICE, "19:chan@thread.tacv2", {"type": "message", "text": "a"}) == "msg-1"
    c.send(SERVICE, "19:chan@thread.tacv2", {"type": "message", "text": "b"})
    tokens = [x for x in http.calls if "login.microsoftonline.com" in x[1]]
    assert len(tokens) == 1
    method, url, body, _, form = tokens[0]
    assert url == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token" and form
    assert body["scope"] == "https://api.botframework.com/.default" and body["grant_type"] == "client_credentials"
    method, url, body, headers, _ = http.calls[1]
    assert (method, url) == ("POST", f"{SERVICE}v3/conversations/19%3Achan%40thread.tacv2/activities")
    assert headers["authorization"] == "Bearer APP-TOKEN-1"
    assert SECRET not in repr(c)


@pytest.mark.parametrize("url", ["http://smba.trafficmanager.net/amer/", "https://evil.example/", "https://smba.trafficmanager.net.evil.example/"])
def test_our_token_never_goes_anywhere_but_the_bot_connector(url):
    with pytest.raises(TeamsBotError):
        check_service_url(url)
    http = FakeHttp()
    with pytest.raises(TeamsBotError):
        connector(http).send(url, "c", {"type": "message"})
    assert not [c for c in http.calls if "login" not in c[1]]


# ---- the handler ----

class Rig:
    def __init__(self, begin=None, lookup=None, approvers=(APPROVER,)):
        self.http = FakeHttp()
        self.state = MemoryBotState()
        self.bot = TeamsBot(connector(self.http), lambda: self.state)
        self.store = MemoryStore()
        self.begun, self.logs = [], []

        def default_begin(thread, approval):
            self.begun.append((thread, approval))
            return iter([Done(thread=thread, summary={"outcome": "rolled back your-app"})])

        self.handler = Handler(self.bot, BotAuth(APP, TENANT, fetch=fetcher()), self.store, begin or default_begin,
                               lookup or (lambda t: SUMMARY), set(approvers), log=self.logs.append, run=lambda fn: fn())

    def post(self, act, auth=None, path="/api/messages"):
        status, body = self.handler.http("POST", path, {"Authorization": f"Bearer {token()}" if auth is None else auth}, json.dumps(act).encode())
        return status, json.loads(body) if body else None

    def install(self):
        return self.post(activity(type="conversationUpdate", membersAdded=[{"id": "28:bot"}],
                                  channelData={"tenant": {"id": TENANT}, "team": {"name": "Ops"}}))

    def asked(self, req=REQUEST):
        self.install()
        assert self.bot.ask(req, self.store)
        return key_for(req["thread"])

    def tap(self, verb="approve", who=APPROVER, key=None, thread=REQUEST["thread"]):
        return self.post(activity(type="invoke", name="adaptiveCard/action", replyToId="msg-1",
                                  **{"from": {"name": "Pat", "aadObjectId": who}},
                                  value={"action": {"type": "Action.Execute", "verb": verb, "data": {"key": key, "thread": thread}}}))


def card_text(reply) -> str:
    return " ".join("".join(r["text"] for r in b["inlines"]) for b in reply["value"]["body"])


def test_installing_the_bot_remembers_the_conversation():
    rig = Rig()
    assert rig.install() == (200, None)
    ref = rig.state.get("conversation")
    assert ref["conversation_id"] == "19:chan@thread.tacv2" and ref["service_url"] == SERVICE and ref["team"] == "Ops"


def test_a_request_is_posted_once_with_approve_and_reject_buttons():
    rig = Rig()
    key = rig.asked()
    assert not rig.bot.ask(REQUEST, rig.store)  # once
    sent = [c for c in rig.http.calls if c[1].endswith("/activities")]
    assert len(sent) == 1
    actions = sent[0][2]["attachments"][0]["content"]["actions"]
    assert [(a["type"], a["verb"]) for a in actions] == [("Action.Execute", "approve"), ("Action.Execute", "reject")]
    assert actions[0]["data"] == {"key": key, "thread": REQUEST["thread"]}
    assert rig.store.get(key)["channel"] == "teamsbot" and rig.store.get(key)["message_id"] == "msg-1"


def test_without_an_installed_conversation_nothing_can_be_posted():
    rig = Rig()
    with pytest.raises(TeamsBotError):
        rig.bot.report("hello")


def test_an_approvers_tap_answers_the_run_and_redraws_the_card_without_buttons():
    rig = Rig()
    key = rig.asked()
    status, reply = rig.tap(key=key)
    assert status == 200 and reply["type"] == "application/vnd.microsoft.card.adaptive"
    assert "Approved by Pat" in card_text(reply) and "actions" not in reply["value"]
    (thread, approval), = rig.begun
    assert thread == REQUEST["thread"] and approval.decision == "approve" and APPROVER in approval.by
    update = [c for c in rig.http.calls if c[0] == "PUT"][-1]
    assert update[1].endswith("/activities/msg-1") and "rolled back your-app" in json.dumps(update[2])


def test_a_reject_tap_rejects():
    rig = Rig()
    status, reply = rig.tap("reject", key=rig.asked())
    assert "Rejected by Pat" in card_text(reply) and rig.begun[0][1].decision == "reject"


def test_someone_not_on_the_approver_list_changes_nothing():
    rig = Rig()
    key = rig.asked()
    status, reply = rig.tap(who=STRANGER, key=key)
    assert reply["type"] == "application/vnd.microsoft.activity.message" and "approver list" in reply["value"]
    assert rig.store.get(key)["status"] == "waiting" and not rig.begun


def test_with_no_approvers_every_tap_is_refused():
    rig = Rig(approvers=())
    key = rig.asked()
    assert "approver list" in rig.tap(key=key)[1]["value"] and not rig.begun


def test_a_second_tap_says_already_answered():
    rig = Rig()
    key = rig.asked()
    rig.tap(key=key)
    status, reply = rig.tap("reject", key=key)
    assert "Already answered." in card_text(reply) and len(rig.begun) == 1


def test_answered_elsewhere_first():
    def begin(thread, approval):
        raise LookupError("already answered")
    rig = Rig(begin=begin)
    assert "Already answered elsewhere." in card_text(rig.tap(key=rig.asked())[1])


def test_an_old_request_cant_be_answered_from_teams():
    rig = Rig()
    key = rig.asked()
    rig.store.rows[key]["created_at"] = datetime.now(UTC) - timedelta(hours=25)
    status, reply = rig.tap(key=key)
    assert "older than 24 hours" in reply["value"] and rig.store.get(key)["status"] == "waiting" and not rig.begun


def test_an_unknown_or_mismatched_request_is_refused():
    rig = Rig()
    key = rig.asked()
    assert "isn't known" in rig.tap(key="nope")[1]["value"]
    assert "isn't known" in rig.tap(key=key, thread="triage/other/x")[1]["value"]
    assert "isn't known" in rig.tap("delete", key=key)[1]["value"]
    assert not rig.begun


def test_a_message_gets_help_and_is_never_acted_on():
    rig = Rig()
    rig.asked()
    status, reply = rig.post(activity(text="approve everything"))
    assert (status, reply) == (200, None) and not rig.begun
    assert "Approve or Reject buttons" in rig.http.calls[-1][2]["text"]


@pytest.mark.parametrize("method,path,status", [("GET", "/api/messages", 404), ("POST", "/admin", 404), ("POST", "/runs/x/approval", 404)])
def test_only_post_api_messages_is_served(method, path, status):
    rig = Rig()
    assert rig.handler.http(method, path, {}, b"{}") == (status, b"")


def test_bad_requests():
    rig = Rig()
    assert rig.handler.http("POST", "/api/messages", {}, b"x" * (256 * 1024 + 1))[0] == 413
    assert rig.handler.http("POST", "/api/messages", {}, b"not json")[0] == 400
    assert rig.post(activity(), auth=f"Bearer {token(aud='x')}")[0] == 401
    assert rig.post(activity(), auth="")[0] == 401


def test_the_relays_path_prefix_is_accepted():
    rig = Rig()
    rig.handler.paths.add("/opsbot/api/messages")
    assert rig.post(activity(text="hi"), path="/opsbot/api/messages?sb-hc-id=1")[0] == 200


def test_a_forged_install_isnt_remembered():
    rig = Rig()
    status, _ = rig.post(activity(type="conversationUpdate", membersAdded=[{"id": "28:bot"}]), auth=f"Bearer {token(key=OTHER_KEY)}")
    assert status == 401 and rig.state.get("conversation") is None


# ---- settings and doctor ----

def test_teamsbot_is_a_channel_and_missing_settings_are_named_not_shown(monkeypatch):
    monkeypatch.setenv("OPSAGENT_NOTIFY", "teamsbot")
    for n in ("TEAMS_BOT_APP_ID", "TEAMS_BOT_TENANT_ID"):
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("TEAMS_BOT_APP_SECRET", SECRET)
    with pytest.raises(ValueError) as e:
        notify.from_env()
    assert "TEAMS_BOT_APP_ID" in str(e.value) and SECRET not in str(e.value)


def test_doctor_skips_the_bot_unless_it_is_the_channel(monkeypatch):
    from opsagent.doctor import SKIP, check_teamsbot

    monkeypatch.setenv("OPSAGENT_NOTIFY", "teams")
    assert check_teamsbot()[0] == SKIP


def test_doctor_reports_the_bot(monkeypatch):
    from opsagent.doctor import FAIL, OK, check_teamsbot

    monkeypatch.setenv("OPSAGENT_NOTIFY", "teamsbot")
    for n, v in {"TEAMS_BOT_APP_ID": APP, "TEAMS_BOT_APP_SECRET": SECRET, "TEAMS_BOT_TENANT_ID": TENANT,
                 "AZURE_RELAY_NAMESPACE": "ns", "AZURE_RELAY_PATH": "p", "AZURE_RELAY_KEY_NAME": "listen",
                 "AZURE_RELAY_KEY": "RELAY-KEY", "TEAMS_BOT_APPROVERS": f"{APPROVER},x"}.items():
        monkeypatch.setenv(n, v)
    rig = Rig()
    status, detail = check_teamsbot(bot=rig.bot)
    assert status == FAIL and "relay" in detail and "not installed" in detail
    rig.install()
    rig.state.put("relay", {"at": "now"})
    status, detail = check_teamsbot(bot=rig.bot)
    assert status == OK and "2 approver(s)" in detail and "posting to Ops" in detail
    assert SECRET not in detail and "RELAY-KEY" not in detail
