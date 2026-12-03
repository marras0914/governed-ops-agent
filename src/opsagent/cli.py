"""`opsagent`: triage a container, answer a paused run, resume one that was cut off, list a run's checkpoints, or run
the Telegram bot.

With OPSAGENT_DB set, every step is checkpointed in Postgres under the incident's thread
(`triage/<container>/<started>`). A proposed restart or rollback pauses the run for a person: if Telegram is set up
(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID) the request goes there and the bot resumes the run on a tap; `approve` does
the same from the command line. An approved write on a live container goes through the gateway (CORDON_URL).

Every invoke carries the same run metadata (tracing.run_config); replayed runs are traced to LangSmith, redacted,
when LANGSMITH_API_KEY is set. Live runs never are.
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import nullcontext
from datetime import UTC, datetime

from langgraph.types import Command

from . import tracing
from .checkpoint import DURABILITY, config, dsn, postgres_saver
from .explain import ModelExplainer, plain
from .graph import build_graph
from .state import Approval, ContainerFacts, Incident, TriageState
from .tools.docker_read import DockerReader, FixtureReader


class NoReader:
    """For answering a paused run: everything after `decide` needs no container facts."""

    def inspect(self, name: str) -> ContainerFacts:
        raise RuntimeError("this run is past the read steps; nothing should read the container now")


def gateway():
    from .tools.gateway import Gateway

    return Gateway.from_env()


def writer():
    """Approved actions go through the gateway when one is set up (CORDON_URL); otherwise they're only recorded."""
    gw = gateway()
    if gw is None:
        return None
    from .tools.gateway import GatewayWriter

    return GatewayWriter(gw)


def tell(state: TriageState) -> None:
    """A run that stopped in `recover`: let the person know in Telegram, if it's set up."""
    from .notify.telegram import Telegram

    tg = Telegram.from_env()
    if tg and tg.ready:
        tg.call("sendMessage", chat_id=tg.chat_id, text=f"{state.incident.container}: {state.outcome}")


def source(a):
    """The reader and the incident, from a fixture or a live container (through the gateway when there is one)."""
    if a.fixture:
        data = json.load(open(a.fixture, encoding="utf-8"))
        incident = Incident.model_validate(data["incident"])
        reader = FixtureReader(data)
    else:
        incident = Incident(container=a.container, reported="manual run", live=True)
        gw = gateway()
        if gw is not None:
            from .tools.gateway import GatewayReader

            reader = GatewayReader(gw)
        else:
            reader = DockerReader()
    if getattr(a, "started", None):
        incident.started = a.started
    elif not incident.started:
        incident.started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ")
    return reader, incident


def summary(graph, cfg, thread: str, out: TriageState | None = None) -> dict:
    snap = graph.get_state(cfg) if out is None else None
    out = out or TriageState.model_validate(snap.values)
    waiting = bool(snap and snap.next == ("approve",))
    return {
        "thread": thread,
        "container": out.incident.container,
        "category": out.diagnosis.category.value if out.diagnosis else None,
        "evidence": out.diagnosis.evidence if out.diagnosis else [],
        "explanation": out.explanation,
        "proposal": out.proposal.action.value if out.proposal else None,
        "reason": out.proposal.reason if out.proposal else "",
        "needs_approval": out.proposal.needs_approval if out.proposal else False,
        "status": "waiting for approval" if waiting else "stopped" if out.failed_step else "done",
        "approval": out.approval.model_dump() if out.approval else None,
        "outcome": out.outcome,
        "path": out.path,
    }


def answer(thread: str, approval: Approval) -> dict:
    """Resume a paused run with a person's answer. Used by `approve` and by the Telegram bot."""
    with postgres_saver(dsn()) as cp:
        graph = build_graph(NoReader(), checkpointer=cp, writer=writer(), on_recover=tell)
        snap = graph.get_state(config(thread))
        if snap.next != ("approve",):
            raise LookupError(f"{thread} isn't waiting for an approval")
        live = TriageState.model_validate(snap.values).incident.live
        cfg = tracing.run_config(thread, live=live, model="none", kind="approve")
        graph.invoke(Command(resume=approval.model_dump()), cfg, durability=DURABILITY)
        return summary(graph, cfg, thread)


def notify(result: dict, graph, cfg) -> None:
    """A run that just paused for approval: send the request to Telegram, once."""
    if result["status"] != "waiting for approval":
        return
    from .notify.requests import PostgresStore
    from .notify.telegram import Telegram

    tg = Telegram.from_env()
    if tg is None or not tg.ready:
        result["telegram"] = "not set up; answer with: opsagent approve --thread ... --decision approve|reject --by NAME"
        return
    request = graph.get_state(cfg).interrupts[0].value
    result["telegram"] = "sent" if tg.ask(request, PostgresStore(dsn())) else "already sent"


def print_json(d: dict) -> None:
    json.dump(d, sys.stdout, indent=2)
    print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="opsagent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def where(p):
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--fixture", help="replay a recorded incident (tests/fixtures/*.json)")
        src.add_argument("--container", help="a container on the Docker engine in DOCKER_HOST")
        p.add_argument("--no-model", action="store_true", help="plain explanation instead of the local model")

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
    a = ap.parse_args(argv)
    tracing.disable_automatic_tracing()

    needs_db = a.cmd in ("approve", "history", "bot", "resume")
    if needs_db and not dsn():
        print(f"Set OPSAGENT_DB to use '{a.cmd}'.", file=sys.stderr)
        return 2

    if a.cmd == "history":
        with postgres_saver(dsn()) as cp:
            graph = build_graph(NoReader(), checkpointer=cp)
            for snap in graph.get_state_history(config(a.thread)):
                print(json.dumps({"step": snap.metadata.get("step"), "next": list(snap.next), "path": snap.values.get("path", [])}))
        return 0

    if a.cmd == "approve":
        try:
            print_json(answer(a.thread, Approval(decision=a.decision, by=a.by, reason=a.reason)))
        except LookupError as e:
            print(str(e), file=sys.stderr)
            return 1
        return 0

    if a.cmd == "bot":
        from .notify.requests import PostgresStore
        from .notify.telegram import Telegram

        tg = Telegram.from_env()
        if tg is None:
            print("Set TELEGRAM_BOT_TOKEN to run the bot.", file=sys.stderr)
            return 2
        if tg.ready:
            print(f"opsagent bot: taking approvals from {len(tg.allowed)} user(s)", flush=True)
        else:
            print("opsagent bot: setup mode. Send /start to the bot; put the ids it replies with in .env as "
                  "TELEGRAM_CHAT_ID (and TELEGRAM_ALLOWED_USERS), then restart the bot.", flush=True)
        tg.run(PostgresStore(dsn()), lambda thread, ap_: answer(thread, ap_)["outcome"], log=lambda m: print(m, flush=True))
        return 0

    reader, incident = source(a)
    explainer = plain if a.no_model else ModelExplainer()
    model = getattr(explainer, "name", "none")
    with (postgres_saver(dsn()) if dsn() else nullcontext(None)) as cp:
        graph = build_graph(reader, explainer, checkpointer=cp, crash_at=getattr(a, "crash_at", None),
                            writer=writer(), on_recover=tell)
        thread = a.thread if a.cmd == "resume" else incident.thread_id
        cfg = tracing.run_config(thread, live=incident.live, model=model, kind=a.cmd)
        if cp is None:
            print_json(summary(graph, None, thread, TriageState.model_validate(graph.invoke(TriageState(incident=incident), cfg))))
            return 0
        saved = graph.get_state(cfg)
        if a.cmd == "resume" and not saved.values:
            print(f"No saved run called {thread}.", file=sys.stderr)
            return 1
        # The same incident is one run: new, it starts; cut off, it carries on; finished or waiting, it's shown as saved.
        if not saved.values:
            graph.invoke(TriageState(incident=incident), cfg, durability=DURABILITY)
        elif saved.next and saved.next != ("approve",):
            graph.invoke(None, cfg, durability=DURABILITY)
        result = summary(graph, cfg, thread)
        notify(result, graph, cfg)
    print_json(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
