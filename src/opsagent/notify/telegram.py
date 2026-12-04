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
import time
import urllib.request
from typing import Callable

from ..state import Approval
from .requests import RequestStore, key_for


class TelegramError(RuntimeError):
    pass


class Telegram:
    name = "telegram"

    def __init__(self, token: str, chat_id: int | None, allowed: set[int], http: Callable[[str, dict], dict] | None = None):
        self.token, self.chat_id, self.allowed = token, chat_id, allowed
        self.http = http or self._http

    @classmethod
    def from_env(cls) -> "Telegram | None":
        """None without a token. With a token but no chat id, the bot runs in setup mode: it answers /start with the
        ids to put in .env, and nobody can approve anything yet."""
        token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        if not token:
            return None
        allowed = {int(x) for x in (os.environ.get("TELEGRAM_ALLOWED_USERS") or chat or "").replace(" ", "").split(",") if x}
        return cls(token, int(chat) if chat else None, allowed)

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

    def report(self, text: str) -> None:
        """A plain message to the chat: no buttons, nothing to answer."""
        self.call("sendMessage", chat_id=self.chat_id, text=text)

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

    def handle(self, update: dict, store: RequestStore, resume: Callable[[str, Approval], str]) -> str | None:
        """One update from getUpdates. Returns what happened, for the log."""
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
        if choice not in ("ok", "no") or not row:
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

    def run(self, store: RequestStore, resume: Callable[[str, Approval], str], poll: int = 30, log=print):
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
                    if (what := self.handle(u, store, resume)):
                        log(f"telegram: {what}")
                except Exception as e:
                    log(f"telegram: couldn't handle an update: {type(e).__name__}: {e}")


def request_text(r: dict) -> str:
    e = html.escape
    action = {"restart": "Restart", "rollback": "Roll back"}.get(r["action"], r["action"])
    return (f"<b>{e(action)} {e(r['container'])}?</b>\n"
            f"{e(r['category'].replace('_', ' '))}: {e('; '.join(r['evidence']))}\n\n"
            f"{e(r['explanation'])}\n\n"
            f"<i>{e(r['reason'])}</i>")
