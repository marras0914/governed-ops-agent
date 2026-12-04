"""Run metadata and LangSmith tracing, within docs/SECURITY.md.

Every run gets the same config shape: a name, tags and metadata (environment, model, thread, version), so runs can
be grouped and compared however they're stored.

LangSmith (cloud) only ever sees replayed runs (fixtures and the eval dataset), and only through a client that
redacts addresses, hostnames, emails and secrets from inputs, outputs and metadata. Live runs are never sent: their
record is local (every step in Postgres, every tool call in the gateway's audit log). LangChain's own automatic
tracing (LANGSMITH_TRACING=true) would send everything unredacted, so `disable_automatic_tracing()` turns it off and
this module's tracer is the only way out. Tracing is on when LANGSMITH_API_KEY is set (a secret: .env only).
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version

from pydantic import BaseModel

PROJECT = "governed-ops-agent"
MASK = "[redacted]"

# Order matters: secrets and URLs before the looser host and number patterns.
REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), "[telegram-token]"),
    # A Teams workflow webhook URL is a secret as a whole (anyone with it can post); its sig= signature especially.
    (re.compile(r"(?i)https?://[^\s\"'<>]*(?:\.logic\.azure\.com|\.powerplatform\.com)\b[^\s\"'<>]*"), "[teams-webhook]"),
    (re.compile(r"(?i)([?&]sig=)[^&\s\"'<>]+"), r"\1" + MASK),
    (re.compile(r"(?i)\b(bearer|token|api[_-]?key|password|secret)(\s*[:=]\s*|\s+)\S+"), r"\1\2" + MASK),
    (re.compile(r"\b(?:sk|lsv2|xox[abp]|ghp|github_pat)[-_][A-Za-z0-9_-]{16,}\b"), "[api-key]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[aws-key]"),
    (re.compile(r"\b(?=[A-Za-z0-9+_-]*\d)(?=[A-Za-z0-9+_-]*[A-Za-z])[A-Za-z0-9+_-]{40,}={0,2}"), "[long-secret]"),
    (re.compile(r"\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b"), "[email]"),
    (re.compile(r"\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.I), "[mac]"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "[ip]"),
    # IPv6, including "::" compression; a hex letter or "::" is required so clock times (17:51:00) survive.
    (re.compile(r"(?<![\w:])(?=[0-9a-f:]*(?:[a-f]|::))(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{1,4}\b", re.I), "[ip]"),
    (re.compile(r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|app|lan|local|home|internal|turtles|ts\.net)\b", re.I), "[host]"),
    (re.compile(r"(?<![\w.])(?:/home|/Users|C:\\Users)[/\\][^/\\\s]+", re.I), "[home]"),
]


def redact(value):
    """The same structure, with anything identifying replaced. Applied to every input, output and metadata dict.

    Nothing passes through unexamined: the graph's steps carry Pydantic objects (the run's state), which become
    dicts and are redacted like everything else, and any other object is turned into redacted text."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        for pattern, repl in REDACTIONS:
            value = pattern.sub(repl, value)
        return value
    if isinstance(value, BaseModel):
        return redact(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {redact(k) if isinstance(k, str) else k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact(v) for v in value] if isinstance(value, (set, frozenset)) else type(value)(redact(v) for v in value)
    return redact(str(value))


def disable_automatic_tracing() -> None:
    """LangChain traces every run, unredacted, when these are set. Only `callbacks()` below may trace."""
    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
        if name in os.environ:
            os.environ[name] = "false"


def enabled() -> bool:
    return bool(os.environ.get("LANGSMITH_API_KEY"))


@lru_cache(maxsize=1)
def client():
    from langsmith import Client

    return Client(hide_inputs=redact, hide_outputs=redact, hide_metadata=redact)


def callbacks(live: bool) -> list:
    """A LangSmith tracer for replayed runs when a key is set; nothing for live runs, ever."""
    if live or not enabled():
        return []
    from langchain_core.tracers.langchain import LangChainTracer

    return [LangChainTracer(client=client(), project_name=os.environ.get("LANGSMITH_PROJECT") or PROJECT)]


def agent_version() -> str:
    try:
        return version("governed-ops-agent")
    except PackageNotFoundError:
        return "dev"


def run_config(thread_id: str, *, live: bool, model: str, kind: str = "triage") -> dict:
    """The config for every invoke: the checkpoint thread plus stable metadata, and the tracer when allowed."""
    environment = "live" if live else "replay"
    return {
        "configurable": {"thread_id": thread_id},
        "run_name": f"opsagent.{kind}",
        "tags": [f"env:{environment}", f"model:{model}", f"kind:{kind}"],
        "metadata": {"environment": environment, "model": model, "thread_id": thread_id, "agent_version": agent_version()},
        "callbacks": callbacks(live),
    }
