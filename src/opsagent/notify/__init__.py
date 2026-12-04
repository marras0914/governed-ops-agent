"""Asking a person: where approval requests and reports go, and the bot that takes the answer.

One channel at a time, picked by OPSAGENT_NOTIFY:
  telegram  Telegram buttons (notify/telegram.py); TELEGRAM_* settings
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

CHANNELS = ("telegram", "none")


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
    """The configured channel, ready to send, or None (not set up, or still in setup mode)."""
    if channel() == "telegram":
        from .telegram import Telegram

        tg = Telegram.from_env()
        return tg if tg and tg.ready else None
    return None
