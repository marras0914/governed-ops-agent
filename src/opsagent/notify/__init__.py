"""Asking a person: where approval requests and reports go, and the bot that takes the answer.

One channel at a time, picked by OPSAGENT_NOTIFY:
  telegram  Telegram buttons (notify/telegram.py); TELEGRAM_* settings
  teams     cards in a Teams channel or chat through a Workflows webhook (notify/teams.py); TEAMS_WEBHOOK_URL.
            Reports and requests only: requests are answered through the API or `opsagent approve`
  teamsbot  the same cards posted by a Teams bot, with Approve and Reject buttons (notify/teamsbot.py), reached
            through an Azure Relay hybrid connection (notify/relay.py); TEAMS_BOT_*, AZURE_RELAY_*. docs/teams-bot.md
  none      nobody is messaged: answer through the API or `opsagent approve`
Unset means telegram if it's set up, else none, which is what the stack did before the setting existed.

A channel is a Notifier: `report` sends a plain message (a read-only host's advice, an escalation, a stopped run);
`ask` sends the approval request for a paused run, once, and records it in the request store. Answers come back
through the channel's own bot and resume the run with runs.answer, under the same first-answer claim as the API
and the CLI.
"""

from __future__ import annotations

import os
from typing import Protocol

CHANNELS = ("telegram", "teams", "teamsbot", "none")


class Notifier(Protocol):
    name: str

    def report(self, text: str) -> None: ...
    def ask(self, request: dict, store) -> bool: ...  # False if this run's request was already sent


def channel() -> str:
    """The configured channel name. An unknown value is an error, not a silent "none": a typo must not mean
    approvals quietly stop being sent."""
    value = (os.environ.get("OPSAGENT_NOTIFY") or "").strip().lower()
    if not value:
        return "telegram" if os.environ.get("TELEGRAM_BOT_TOKEN") else "none"
    if value not in CHANNELS:
        raise ValueError(f"OPSAGENT_NOTIFY={value!r}: expected one of {', '.join(CHANNELS)}")
    return value


def from_env() -> Notifier | None:
    """The configured channel, ready to send, or None (not set up, or still in setup mode). Teams chosen but without
    a usable webhook URL is an error, like a misspelled channel: it must not quietly tell nobody."""
    ch = channel()
    if ch == "telegram":
        from .telegram import Telegram

        tg = Telegram.from_env()
        return tg if tg and tg.ready else None
    if ch == "teams":
        from .teams import TeamsWebhook

        teams = TeamsWebhook.from_env()  # ValueError for a URL that isn't a Teams workflow
        if teams is None:
            raise ValueError("OPSAGENT_NOTIFY=teams but TEAMS_WEBHOOK_URL isn't set")
        return teams
    if ch == "teamsbot":
        from .teamsbot import TeamsBot

        return TeamsBot.from_env()  # ValueError naming the missing settings
    return None
