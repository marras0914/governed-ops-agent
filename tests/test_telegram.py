"""The Telegram side with a stand-in for the Bot API: the request message, who may answer, and answering once."""

from opsagent.notify.requests import MemoryStore, key_for
from opsagent.notify.telegram import Telegram, request_text

REQ = {"thread": "triage/family-app/2026-11-25T17:51Z", "container": "family-app", "category": "crash_loop",
       "evidence": ["restarting, 6 restarts, last exit code 1", "recreated 4 minutes ago"],
       "explanation": "It can't find /app/money-server.js <probably not copied>.", "action": "rollback",
       "reason": "It broke right after being recreated; roll back to family-app:previous."}
ME, STRANGER = 111, 999


class FakeApi:
    def __init__(self):
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, params))
        return {"message_id": 42} if method == "sendMessage" else True


def bot():
    api = FakeApi()
    return Telegram("TOKEN", chat_id=555, allowed={ME}, http=api), api


def tap(user, data, text="the request"):
    return {"update_id": 1, "callback_query": {"id": "cb1", "from": {"id": user, "username": "marco"}, "data": data,
                                               "message": {"text": text}}}


def test_the_request_message_has_two_buttons_within_telegram_limits():
    tg, api = bot()
    store = MemoryStore()
    assert tg.ask(REQ, store) is True
    method, p = api.calls[0]
    assert method == "sendMessage" and p["chat_id"] == 555 and p["parse_mode"] == "HTML"
    buttons = p["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Approve", "Reject"]
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons)
    assert "<b>Roll back family-app?</b>" in p["text"] and "&lt;probably not copied&gt;" in p["text"], "escaped"
    assert tg.ask(REQ, store) is False and len(api.calls) == 1, "one message per paused run"


def test_only_allowed_people_can_answer():
    tg, api = bot()
    store = MemoryStore()
    tg.ask(REQ, store)
    resumed = []
    what = tg.handle(tap(STRANGER, f"ok|{key_for(REQ['thread'])}"), store, lambda t, a: resumed.append((t, a)) or "x")
    assert resumed == [] and "refused" in what
    assert api.calls[-1] == ("answerCallbackQuery", {"callback_query_id": "cb1", "text": "You can't approve this."})
    assert store.get(key_for(REQ["thread"]))["status"] == "waiting"


def test_a_tap_resumes_the_run_once():
    tg, api = bot()
    store = MemoryStore()
    tg.ask(REQ, store)
    resumed = []

    def resume(thread, approval):
        resumed.append((thread, approval.decision, approval.by))
        return "Approved by marco. Would roll back family-app now."

    key = key_for(REQ["thread"])
    assert tg.handle(tap(ME, f"ok|{key}"), store, resume) == f"approve {REQ['thread']}"
    assert resumed == [(REQ["thread"], "approve", "marco")]
    edit = next(p for m, p in api.calls if m == "editMessageText")
    assert edit["message_id"] == 42 and "Approved by marco." in edit["text"]
    assert tg.handle(tap(ME, f"no|{key}"), store, resume) == "already answered"
    assert len(resumed) == 1, "a second tap can't resume the run again"


def test_unknown_or_garbled_buttons_do_nothing():
    tg, _ = bot()
    store = MemoryStore()
    assert tg.handle(tap(ME, "ok|nope"), store, lambda *a: "x") == "unknown request"
    assert tg.handle(tap(ME, "drop table"), store, lambda *a: "x") == "unknown request"


def test_start_tells_you_the_chat_id():
    tg, api = bot()
    tg.handle({"update_id": 2, "message": {"text": "/start", "chat": {"id": 555}, "from": {"id": ME}}}, MemoryStore(), lambda *a: "x")
    assert api.calls[-1][1]["text"] == "This chat's id is 555; your user id is 111."


def test_setup_mode_answers_start_but_nobody_can_approve(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USERS", raising=False)
    tg = Telegram.from_env()
    assert tg is not None and not tg.ready and tg.allowed == set()
    api = FakeApi()
    tg.http = api
    assert "refused" in tg.handle(tap(ME, "ok|abc"), MemoryStore(), lambda *a: "x")


def test_allowed_defaults_to_the_private_chat(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111")
    monkeypatch.delenv("TELEGRAM_ALLOWED_USERS", raising=False)
    tg = Telegram.from_env()
    assert tg.ready and tg.allowed == {111}


def test_request_text_reads_well():
    t = request_text(REQ)
    assert t.startswith("<b>Roll back family-app?</b>\ncrash loop: restarting, 6 restarts")
    assert "Test" not in t


def test_a_request_from_a_replayed_sample_says_it_is_a_test():
    t = request_text({**REQ, "test": True})
    assert t.startswith("<b>Test: Roll back family-app?</b>")
    assert t.endswith("<i>Test only: a replayed sample incident, not a real container. Answering it changes nothing.</i>")
