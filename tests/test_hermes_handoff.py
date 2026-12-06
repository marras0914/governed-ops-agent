"""The "Ask Hermes" button: who can send, what is sent, how it's signed, and sending once."""

import hashlib
import hmac
import json

import pytest

from opsagent.notify.hermes import EVENT, HermesError, HermesHandoff, handoff_key, payload, sign
from opsagent.notify.requests import MemoryStore, key_for
from opsagent.notify.telegram import Telegram
from test_telegram import ME, STRANGER, FakeApi, tap

SECRET = "s" * 32
URL = "http://hermes.example:8644/webhooks/ops-handoff"
RUN = {"thread": "triage/leo/web/2026-12-05T10:00Z", "host": "leo", "container": "web", "category": "crash_loop",
       "evidence": ["restarting, 5 restarts", "exit code 1"], "explanation": "It can't reach its database.",
       "proposal": "restart", "reason": "Restarts have helped before.", "status": "done", "path": ["observe"]}


class FakeHermes:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, url, body, headers):
        if self.fail:
            raise HermesError("Hermes answered 502")
        self.sent.append((url, json.loads(body), headers, body))


def bot(hermes=None):
    api = FakeApi()
    handoff = HermesHandoff(URL, SECRET, http=hermes) if hermes else None
    return Telegram("TOKEN", chat_id=555, allowed={ME}, http=api, handoff=handoff), api


def lookup(thread):
    return RUN if thread == RUN["thread"] else None


def test_a_report_gets_the_button_only_with_a_handoff():
    tg, api = bot()
    tg.report("leo: web (crash loop)", thread=RUN["thread"], store=MemoryStore())
    assert "reply_markup" not in api.calls[-1][1]

    tg, api = bot(FakeHermes())
    store = MemoryStore()
    tg.report("leo: web (crash loop)", thread=RUN["thread"], store=store)
    button = api.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]
    assert button == {"text": "Ask Hermes", "callback_data": f"hx|{handoff_key(RUN['thread'])}"}
    assert len(button["callback_data"].encode()) <= 64
    assert store.get(handoff_key(RUN["thread"]))["channel"] == "hermes"
    assert handoff_key(RUN["thread"]) != key_for(RUN["thread"]), "never the approval request's key"


def test_a_tap_sends_the_run_once_signed():
    hermes = FakeHermes()
    tg, api = bot(hermes)
    store = MemoryStore()
    tg.report("text", thread=RUN["thread"], store=store)
    key = handoff_key(RUN["thread"])
    assert tg.handle(tap(ME, f"hx|{key}"), store, lambda *a: "x", lookup) == f"handed {RUN['thread']} to Hermes"
    url, body, headers, raw = hermes.sent[0]
    assert url == URL and body["event_type"] == EVENT and body["requested_by"] == "marco"
    assert body["container"] == "web" and body["category"] == "crash loop"
    assert body["evidence"] == "restarting, 5 restarts; exit code 1"
    assert "path" not in body
    expected = hmac.new(SECRET.encode(), f"{headers['X-Webhook-Timestamp']}.".encode() + raw, hashlib.sha256).hexdigest()
    assert headers["X-Webhook-Signature-V2"] == expected
    assert headers["X-Request-ID"] == key, "Hermes drops a repeat of the same delivery"
    assert "Handed to Hermes by marco." in next(p for m, p in api.calls if m == "editMessageText")["text"]
    assert tg.handle(tap(ME, f"hx|{key}"), store, lambda *a: "x", lookup) == "already handed"
    assert len(hermes.sent) == 1


def test_strangers_cant_send():
    hermes = FakeHermes()
    tg, _ = bot(hermes)
    store = MemoryStore()
    tg.report("text", thread=RUN["thread"], store=store)
    assert "refused" in tg.handle(tap(STRANGER, f"hx|{handoff_key(RUN['thread'])}"), store, lambda *a: "x", lookup)
    assert hermes.sent == []


def test_a_failed_send_can_be_tapped_again():
    tg, api = bot(FakeHermes(fail=True))
    store = MemoryStore()
    tg.report("text", thread=RUN["thread"], store=store)
    key = handoff_key(RUN["thread"])
    assert "handoff failed" in tg.handle(tap(ME, f"hx|{key}"), store, lambda *a: "x", lookup)
    assert api.calls[-1][1]["text"] == "Couldn't reach Hermes; try again."
    assert store.get(key)["status"] == "waiting"


def test_the_hermes_button_cant_approve_and_approve_cant_hand_off():
    tg, _ = bot(FakeHermes())
    store = MemoryStore()
    tg.report("text", thread=RUN["thread"], store=store)
    resumed = []
    assert tg.handle(tap(ME, f"ok|{handoff_key(RUN['thread'])}"), store, lambda *a: resumed.append(a), lookup) == "unknown request"
    assert resumed == []
    store.add(key_for("other"), "other", 555, 7)  # an approval request's row
    assert tg.handle(tap(ME, f"hx|{key_for('other')}"), store, lambda *a: "x", lookup) == "unknown request"


def test_settings(monkeypatch):
    monkeypatch.delenv("HERMES_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("HERMES_WEBHOOK_SECRET", raising=False)
    assert HermesHandoff.from_env() is None
    monkeypatch.setenv("HERMES_WEBHOOK_URL", URL)
    monkeypatch.setenv("HERMES_WEBHOOK_SECRET", "short")
    with pytest.raises(ValueError) as e:
        HermesHandoff.from_env()
    assert "short" not in str(e.value)
    with pytest.raises(ValueError) as e:
        HermesHandoff("https://hermes.example/secret-path", SECRET)
    assert "secret-path" not in str(e.value), "the URL is never quoted"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    assert Telegram.from_env().handoff is None, "a bad handoff setting doesn't stop approvals"
    monkeypatch.setenv("HERMES_WEBHOOK_SECRET", SECRET)
    assert repr(Telegram.from_env().handoff) == "HermesHandoff()"


def test_long_log_text_is_cut():
    body = payload({**RUN, "explanation": "x" * 10_000}, "marco")
    assert len(body["explanation"]) < 4100 and body["explanation"].endswith("[cut]")


def test_signature_matches_hermes_v2():
    h = sign(SECRET, b'{"a":1}', now=1_700_000_000)
    assert h["X-Webhook-Timestamp"] == "1700000000"
    assert h["X-Webhook-Signature-V2"] == hmac.new(SECRET.encode(), b'1700000000.{"a":1}', hashlib.sha256).hexdigest()
