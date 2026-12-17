"""`opsagent`: triage a container, answer a paused run, resume one that was cut off, list a run's checkpoints, run the
Telegram bot, watch the engine for trouble, serve the API, check a box's setup (doctor), post a daily status card
(daily), send a test message to the chat channel (notify-test), check that a container's code can be read
(code-check), print a run's proposed patch (patch), or open it as a draft pull request (open-pr). The run logic
lives in runs.py; this is the shell.

With OPSAGENT_DB set, every step is checkpointed in Postgres under the incident's thread
(`triage/<container>/<started>`). A proposed restart or rollback pauses the run for a person: the chat channel
(OPSAGENT_NOTIFY; Telegram buttons, or a Teams card saying how to answer), the API, or `opsagent approve`; the first
answer wins. An approved write on a
live container goes through the gateway (CORDON_URL).

Every invoke carries the same run metadata (tracing.run_config); replayed runs are traced to LangSmith, redacted,
when LANGSMITH_API_KEY is set. Live runs never are.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime

from . import runs, tracing
from .checkpoint import config, dsn, postgres_saver
from .events import Done, Error
from .explain import ModelExplainer, plain
from .graph import build_graph
from .state import Approval, Incident
from .tools.docker_read import DockerReader, FixtureReader


def source(a):
    """The reader and the incident, from a fixture or a live container (through the gateway when there is one)."""
    if a.fixture:
        data = json.load(open(a.fixture, encoding="utf-8"))
        incident = Incident.model_validate(data["incident"])
        reader = FixtureReader(data)
    else:
        gw, host = runs.gateway(), getattr(a, "host", "") or ""
        if gw is not None:
            from .tools.gateway import GatewayReader

            reader = GatewayReader(gw, host)
        elif host:
            raise SystemExit(f"--host {host} needs the gateway (CORDON_URL): read-only hosts are only reached through it")
        else:
            reader = DockerReader()
        if not getattr(a, "started", None):
            from .watch import live_incident

            # keyed like the watcher's, so one breakage is one run whoever starts it
            incident = live_incident(reader, a.container, reported="manual run")
            incident.host = host
            return reader, incident
        incident = Incident(container=a.container, reported="manual run", live=True, host=host)
    if getattr(a, "started", None):
        incident.started = a.started
    elif not incident.started:
        incident.started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ")
    return reader, incident


def print_json(d: dict) -> None:
    json.dump(d, sys.stdout, indent=2)
    print()


def run_teamsbot() -> int:
    """The Teams bot: the relay listener, handing each request to the bot handler (notify/teamsbot.py, relay.py)."""
    import asyncio
    import os

    from .notify.relay import Relay
    from .notify.requests import PostgresStore
    from .notify.teamsbot import DEFAULT_MAX_AGE_HOURS, BotAuth, Handler, PostgresBotState, TeamsBot, approvers_from_env

    log = lambda m: print(m, flush=True)  # noqa: E731
    try:
        bot = TeamsBot.from_env()
        approvers = approvers_from_env()
        from .pullrequests import PostgresPRQueue
        from .pullrequests import enabled as prs_enabled

        handler = Handler(bot, BotAuth(os.environ["TEAMS_BOT_APP_ID"].strip(), os.environ["TEAMS_BOT_TENANT_ID"].strip()),
                          PostgresStore(dsn()), runs.begin_answer, runs.lookup, approvers,
                          float(os.environ.get("TEAMS_BOT_MAX_AGE_HOURS") or DEFAULT_MAX_AGE_HOURS),
                          relay_path=os.environ.get("AZURE_RELAY_PATH", ""), log=log,
                          pr_queue=PostgresPRQueue(dsn()) if prs_enabled() else None)
        beat = PostgresBotState(dsn())
        relay = Relay.from_env(handler.http, log=log,
                               heartbeat=lambda: beat.put("relay", {"at": datetime.now(UTC).isoformat()}))
    except ValueError as e:
        print(f"opsagent teamsbot: {e}", file=sys.stderr)
        return 2
    log(f"opsagent teamsbot: {len(approvers)} approver(s); taps older than "
        f"{os.environ.get('TEAMS_BOT_MAX_AGE_HOURS') or DEFAULT_MAX_AGE_HOURS} h are refused")
    asyncio.run(relay.run_forever())
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="opsagent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def where(p):
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--fixture", help="replay a recorded incident (tests/fixtures/*.json)")
        src.add_argument("--container", help="a live container (through the gateway when CORDON_URL is set)")
        p.add_argument("--no-model", action="store_true", help="plain explanation instead of the model")
        p.add_argument("--host", default="", help="a read-only host behind the gateway (e.g. leo): diagnose, never act")

    t = sub.add_parser("triage", help="diagnose one container; a restart or rollback waits for a person")
    where(t)
    t.add_argument("--started", help="when the problem started (ISO); with the container, it names the run")
    t.add_argument("--crash-at", help="for the resume test: die as this step starts, like kill -9")
    r = sub.add_parser("resume", help="continue a checkpointed run that was cut off")
    where(r)
    r.add_argument("--thread", required=True)
    ok = sub.add_parser("approve", help="answer a run that's waiting for approval")
    ok.add_argument("--thread", required=True)
    ok.add_argument("--decision", required=True, choices=["approve", "reject"])
    ok.add_argument("--by", required=True, help="who is answering")
    ok.add_argument("--reason", default="")
    h = sub.add_parser("history", help="list a run's checkpoints, newest first")
    h.add_argument("--thread", required=True)
    sub.add_parser("bot", help="run the Telegram bot that takes approvals (needs TELEGRAM_* and OPSAGENT_DB)")
    sub.add_parser("teamsbot", help="run the Teams bot: hold the Azure Relay listener and take button taps "
                                    "(OPSAGENT_NOTIFY=teamsbot, TEAMS_BOT_*, AZURE_RELAY_*)")
    w = sub.add_parser("watch", help="poll the engine through the gateway and triage containers in trouble")
    w.add_argument("--every", type=int, default=60, help="seconds between checks")
    w.add_argument("--once", action="store_true", help="check once and exit")
    on = w.add_mutually_exclusive_group()
    on.add_argument("--host", default="", help="a read-only host behind the gateway (e.g. leo): report, never act")
    on.add_argument("--remote", action="store_true", help="the read-only host named in OPSAGENT_REMOTE_HOST")
    on.add_argument("--pm2", action="store_true", help="the read-only pm2 host named in OPSAGENT_PM2_HOST (docs/pm2-hosts.md)")
    sub.add_parser("doctor", help="check this box's setup: database, policy, gateway, remote host, chat channel")
    dl = sub.add_parser("daily", help="post a status card every day at DAILY_AT in DAILY_TZ (default 07:30 America/Chicago)")
    dl.add_argument("--once", action="store_true", help="post one card now and exit")
    sub.add_parser("notify-test", help="send one test message to the chat channel (OPSAGENT_NOTIFY)")
    cc = sub.add_parser("code-check", help="find a container's repository and read the code its errors point to (SOURCE_GIT_*)")
    cc.add_argument("--container", required=True)
    cc.add_argument("--host", default="", help="a read-only host behind the gateway (e.g. leo)")
    cc.add_argument("--show", action="store_true", help="print the code lines too")
    cc.add_argument("--hint", action="store_true", help="also ask the model for the code hint, as a run would")
    cc.add_argument("--propose", action="store_true", help="also ask for a fix as a diff and check it; nothing is applied")
    cc.add_argument("--frame", action="append", default=[], metavar="PATH:LINE",
                    help="simulate a stack trace at this file and line (repeatable), to try a container that isn't failing")
    cc.add_argument("--error", default="", help="the error line for the simulated trace")
    pt = sub.add_parser("patch", help="print a run's proposed patch (OPSAGENT_PROPOSE_PATCHES); it was never applied")
    pt.add_argument("--thread", required=True)
    op = sub.add_parser("open-pr", help="open a run's proposed patch as a draft pull request; running it is the "
                                        "approval, nothing is merged (OPSAGENT_OPEN_PRS, the pullrequest service)")
    op.add_argument("--thread", required=True)
    op.add_argument("--by", required=True, help="who is approving it")
    pw = sub.add_parser("pr-worker", help="open the draft pull requests approvers ask for with the Teams button "
                                          "(the pullrequest service; it alone holds the write token)")
    pw.add_argument("--every", type=int, default=10, help="seconds between looks at the queue")
    s = sub.add_parser("api", help="serve the HTTP API (needs OPSAGENT_API_TOKEN)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8077)
    a = ap.parse_args(argv)
    tracing.disable_automatic_tracing()

    needs_db = a.cmd in ("approve", "history", "bot", "teamsbot", "resume", "watch", "patch", "open-pr", "pr-worker")
    if needs_db and not dsn():
        print(f"Set OPSAGENT_DB to use '{a.cmd}'.", file=sys.stderr)
        return 2

    if a.cmd == "history":
        with postgres_saver(dsn()) as cp:
            graph = build_graph(runs.NoReader(), checkpointer=cp)
            for snap in graph.get_state_history(config(a.thread)):
                print(json.dumps({"step": snap.metadata.get("step"), "next": list(snap.next), "path": snap.values.get("path", [])}))
        return 0

    if a.cmd == "approve":
        try:
            print_json(runs.answer(a.thread, Approval(decision=a.decision, by=a.by, reason=a.reason)))
        except LookupError as e:
            print(str(e), file=sys.stderr)
            return 1
        return 0

    if a.cmd == "bot":
        from .notify import channel
        from .notify.requests import PostgresStore
        from .notify.telegram import Telegram

        if (ch := channel()) != "telegram":
            print(f"The chat channel is {ch!r} (OPSAGENT_NOTIFY): this bot is for Telegram, so it has nothing to do. "
                  "Approvals go through the API or `opsagent approve`.")
            return 0
        tg = Telegram.from_env()
        if tg is None:
            print("Telegram isn't set up (TELEGRAM_BOT_TOKEN); approvals go through the API or `opsagent approve`.")
            return 0
        if tg.ready:
            print(f"opsagent bot: taking approvals from {len(tg.allowed)} user(s)", flush=True)
        else:
            print("opsagent bot: setup mode. Send /start to the bot; put the ids it replies with in .env as "
                  "TELEGRAM_CHAT_ID (and TELEGRAM_ALLOWED_USERS), then restart the bot.", flush=True)
        if tg.handoff:
            print("opsagent bot: reports carry an 'Ask Hermes' button", flush=True)
        tg.run(PostgresStore(dsn()), lambda thread, ap_: runs.answer(thread, ap_)["outcome"], log=lambda m: print(m, flush=True),
               lookup=runs.lookup)
        return 0

    if a.cmd == "teamsbot":
        from .notify import channel

        if (ch := channel()) != "teamsbot":
            print(f"The chat channel is {ch!r} (OPSAGENT_NOTIFY): the Teams bot has nothing to do.")
            return 0
        return run_teamsbot()

    if a.cmd == "watch":
        from .tools.gateway import pm2_host, remote_host
        from .watch import watch

        return watch(every=a.every, once=a.once, host=remote_host() if a.remote else pm2_host() if a.pm2 else a.host)

    if a.cmd == "doctor":
        from .doctor import doctor

        return doctor()

    if a.cmd == "daily":
        from .daily import daily

        return daily(once=a.once)

    if a.cmd == "notify-test":
        n = runs.notifier()
        if n is None:
            print("No chat channel is set up (OPSAGENT_NOTIFY, and that channel's settings).", file=sys.stderr)
            return 1
        n.report("opsagent: test message\n\nIf you can read this, reports and approval requests will reach this "
                 "channel. Nothing was changed anywhere.")
        print(f"sent ({n.name})")
        return 0

    if a.cmd == "code-check":
        from .sources import code_check

        a.fixture, a.started = None, "manual"  # a live container, read like triage reads it; no run is started
        return code_check(source(a)[0], a.container, show=a.show, hint=a.hint, propose=a.propose, frame=a.frame,
                          error=a.error)

    if a.cmd == "patch":
        s = runs.lookup(a.thread)
        if s is None:
            print(f"No saved run called {a.thread}.", file=sys.stderr)
            return 1
        if not s.get("patch"):
            print(f"{a.thread} has no proposed patch.", file=sys.stderr)
            return 1
        print(s["patch"], end="")
        return 0

    if a.cmd == "open-pr":
        from .pullrequests import open_pr_cli

        return open_pr_cli(a.thread, a.by)

    if a.cmd == "pr-worker":
        from .pullrequests import worker

        return worker(every=a.every, log=lambda m: print(m, flush=True))

    if a.cmd == "api":
        from .api import serve

        return serve(a.host, a.port)

    reader, incident = source(a)
    explainer = plain if a.no_model else ModelExplainer()
    events = runs.triage(reader, incident, explainer, model=getattr(explainer, "name", "none"),
                         thread=a.thread if a.cmd == "resume" else None, resume_only=a.cmd == "resume",
                         crash_at=getattr(a, "crash_at", None))
    for e in events:
        if isinstance(e, Error):
            print(e.message, file=sys.stderr)
            return 1
        if isinstance(e, Done):
            print_json(e.summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
