"""Approvals over Telegram: one message per paused run with Approve and Reject buttons, and a long-polling bot that
turns a tap into an Approval and resumes the run.

Only the people in TELEGRAM_ALLOWED_USERS can answer (their numeric Telegram user ids); a tap from anyone else is
refused and changes nothing. Uses the Bot API over HTTPS with the standard library only.
Settings: TELEGRAM_BOT_TOKEN (secret, .env only), TELEGRAM_CHAT_ID (where requests go), TELEGRAM_ALLOWED_USERS.
"""

from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.request
from typing import Callable

from ..state import Approval
from .hermes import HermesHandoff, handoff_key
from .requests import RequestStore, key_for


class TelegramError(RuntimeError):
    pass


class Telegram:
    name = "telegram"

    def __init__(self, token: str, chat_id: int | None, allowed: set[int], http: Callable[[str, dict], dict] | None = None,
                 handoff: HermesHandoff | None = None):
        self.token, self.chat_id, self.allowed = token, chat_id, allowed
        self.http = http or self._http
        self.handoff = handoff  # set: reports about a run get an "Ask Hermes" button

    @classmethod
    def from_env(cls) -> "Telegram | None":
        """None without a token. With a token but no chat id, the bot runs in setup mode: it answers /start with the
        ids to put in .env, and nobody can approve anything yet."""
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if not token:
            return None
        allowed = {int(x) for x in (os.environ.get("TELEGRAM_ALLOWED_USERS") or chat or "").replace(" ", "").split(",") if x}
        try:
            handoff = HermesHandoff.from_env()
        except ValueError:  # a bad optional button must not stop approvals; `opsagent doctor` says what's wrong
            handoff = None
        return cls(token, int(chat) if chat else None, allowed, handoff=handoff)

    @property
    def ready(self) -> bool:
        return self.chat_id is not None and bool(self.allowed)

    def _http(self, method: str, params: dict) -> dict:
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}", data=json.dumps(params).encode(),
                                     headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 15) as r:
            body = json.load(r)
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('description', 'failed')}")  # the token never appears here
        return body["result"]

    def call(self, method: str, **params) -> dict:
        return self.http(method, params)

    def report(self, text: str, thread: str | None = None, store: RequestStore | None = None) -> None:
        """A message to the chat. Nothing to approve; with a Hermes handoff set up and the run it's about, it has one
        button, "Ask Hermes", which sends that run to Hermes when an allowed person taps it."""
        fmt = {"text": fenced_html(text), "parse_mode": "HTML"} if "```" in text else {"text": text}
        if len(fmt["text"]) > 4096:  # Telegram's limit: drop the patch rather than the report
            fmt = {"text": re.sub(r"^```.*?^```[ \t]*$", "(too long for Telegram: opsagent patch --thread THREAD shows it)",
                                  text, flags=re.S | re.M)[:4096]}
        if not (self.handoff and thread and store):
            self.call("sendMessage", chat_id=self.chat_id, **fmt)
            return
        key = handoff_key(thread)
        msg = self.call("sendMessage", chat_id=self.chat_id, **fmt,
                        reply_markup={"inline_keyboard": [[{"text": "Ask Hermes", "callback_data": f"hx|{key}"}]]})
        store.add(key, thread, self.chat_id, msg["message_id"], channel="hermes")

    def ask(self, request: dict, store: RequestStore) -> bool:
        """Send the approval message for a paused run, once. False if it was already sent."""
        key = key_for(request["thread"])
        if store.get(key):
            return False
        msg = self.call("sendMessage", chat_id=self.chat_id, text=request_text(request), parse_mode="HTML",
                        reply_markup={"inline_keyboard": [[{"text": "Approve", "callback_data": f"ok|{key}"},
                                                           {"text": "Reject", "callback_data": f"no|{key}"}]]})
        store.add(key, request["thread"], self.chat_id, msg["message_id"], channel=self.name)
        return True

    def _edit(self, row: dict, text: str) -> None:
        # The store keeps ids as text (other channels' ids are strings); Telegram's are integers.
        self.call("editMessageText", chat_id=int(row["chat_id"]), message_id=int(row["message_id"]), parse_mode="HTML",
                  text=text)

    def handle(self, update: dict, store: RequestStore, resume: Callable[[str, Approval], str],
               lookup: Callable[[str], dict | None] | None = None) -> str | None:
        """One update from getUpdates. Returns what happened, for the log. `lookup` finds a run's saved summary, for
        the "Ask Hermes" button."""
        cq = update.get("callback_query")
        if not cq:
            m = update.get("message") or {}
            if m.get("text", "").startswith("/start"):
                self.call("sendMessage", chat_id=m["chat"]["id"], text=f"This chat's id is {m['chat']['id']}; your user id is {m['from']['id']}.")
            return None
        user = cq.get("from", {})
        if user.get("id") not in self.allowed:
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="You can't approve this.")
            return f"refused a tap from user {user.get('id')}"
        choice, _, key = str(cq.get("data", "")).partition("|")
        row = store.get(key)
        if choice == "hx" and row and row["channel"] == "hermes":
            return self._hand_to_hermes(cq, user, key, row, store, lookup)
        if choice not in ("ok", "no") or not row or row["channel"] == "hermes":
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="That request isn't known.")
            return "unknown request"
        decision = "approve" if choice == "ok" else "reject"
        if not store.close(key, decision):
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Already answered.")
            return "already answered"
        who = user.get("username") or user.get("first_name") or str(user.get("id"))
        try:
            outcome = resume(row["thread"], Approval(decision=decision, by=who, reason="" if decision == "approve" else "Rejected in Telegram."))
        except LookupError:  # answered first through the API or the command line
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Already answered elsewhere.")
            self._edit(row, f"{html.escape(cq.get('message', {}).get('text', ''))}\n\n<b>Already answered elsewhere.</b>")
            return f"already answered elsewhere: {row['thread']}"
        self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Approved" if decision == "approve" else "Rejected")
        self._edit(row, f"{html.escape(cq.get('message', {}).get('text', ''))}\n\n"
                        f"<b>{'Approved' if decision == 'approve' else 'Rejected'} by {html.escape(who)}.</b>\n{html.escape(outcome)}")
        return f"{decision} {row['thread']}"

    def _hand_to_hermes(self, cq: dict, user: dict, key: str, row: dict, store: RequestStore,
                        lookup: Callable[[str], dict | None] | None) -> str:
        """The first tap sends the run to Hermes; a failed send reopens the button so it can be tapped again."""
        summary = lookup(row["thread"]) if self.handoff and lookup else None
        if summary is None:
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Hermes isn't set up here, or the run is gone.")
            return f"couldn't hand {row['thread']} to Hermes"
        if not store.close(key, "handed"):
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Already handed to Hermes.")
            return "already handed"
        who = user.get("username") or user.get("first_name") or str(user.get("id"))
        try:
            self.handoff.send(summary, requested_by=who)
        except Exception as e:  # HermesError, or anything else: the person must hear it didn't go
            store.reopen(key)
            self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Couldn't reach Hermes; try again.")
            return f"handoff failed for {row['thread']}: {type(e).__name__}: {e}"
        self.call("answerCallbackQuery", callback_query_id=cq["id"], text="Sent to Hermes")
        self._edit(row, f"{html.escape(cq.get('message', {}).get('text', ''))}\n\n"
                        f"<b>Handed to Hermes by {html.escape(who)}.</b> It answers in its own chat.")
        return f"handed {row['thread']} to Hermes"

    def run(self, store: RequestStore, resume: Callable[[str, Approval], str], poll: int = 30, log=print,
            lookup: Callable[[str], dict | None] | None = None):
        """The bot: long-poll for taps forever. Network errors back off and retry."""
        offset = None
        while True:
            try:
                updates = self.call("getUpdates", offset=offset, timeout=poll, allowed_updates=["callback_query", "message"])
            except Exception as e:  # a dropped connection or Telegram hiccup must not kill the bot
                log(f"telegram: {type(e).__name__}, retrying in 10 s")
                time.sleep(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    if (what := self.handle(u, store, resume, lookup)):
                        log(f"telegram: {what}")
                except Exception as e:
                    log(f"telegram: couldn't handle an update: {type(e).__name__}: {e}")


def fenced_html(text: str) -> str:
    """Plain report text as Telegram HTML: everything escaped, and each ``` fenced block (a proposed patch) in <pre>."""
    parts = re.split(r"^```[ \t]*\n(.*?)\n?^```[ \t]*$", text, flags=re.S | re.M)
    return "".join(f"<pre>{html.escape(p)}</pre>" if i % 2 else html.escape(p) for i, p in enumerate(parts))


def request_text(r: dict) -> str:
    e = html.escape
    from ..patches import PATCH_HEAD
    from .teams import TEST_FOOTER, TEST_TITLE, code_paragraph

    action = {"restart": "Restart", "rollback": "Roll back"}.get(r["action"], r["action"])
    test = bool(r.get("test"))
    code = "".join(f"{e(p)}\n\n" for p in code_paragraph(r))
    if r.get("patch"):
        code += f"{e(PATCH_HEAD)}\n<pre>{e(r['patch'].rstrip())}</pre>\n\n"
    return (f"<b>{e(TEST_TITLE) if test else ''}{e(action)} {e(r['container'])}?</b>\n"
            f"{e(r['category'].replace('_', ' '))}: {e('; '.join(r['evidence']))}\n\n"
            f"{e(r['explanation'])}\n\n"
            f"{code}"
            f"<i>{e(r['reason'])}</i>"
            + (f"\n\n<i>{e(TEST_FOOTER)}</i>" if test else ""))
