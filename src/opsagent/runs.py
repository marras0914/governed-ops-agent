"""Starting and answering runs: the one place the CLI, the API, the chat bot and the watcher go through.

A run is a stream of typed events (events.py). With OPSAGENT_DB set every step is checkpointed under the incident's
thread, so the same incident is one run: new, it starts; cut off, it carries on; waiting or finished, it's shown as
saved. People are told through one chat channel (notify/, OPSAGENT_NOTIFY). A paused run is answered once: every
way of answering (the chat bot, the CLI, the API) first claims the answer in
`opsagent_answers`, and only the first claim resumes the run.
"""

from __future__ import annotations

from contextlib import ExitStack, nullcontext
from typing import Iterator

from langgraph.types import Command

from . import tracing
from .checkpoint import DURABILITY, config, dsn, postgres_saver
from .events import Done, Error, Event, Paused, Step, step_detail
from .graph import build_graph
from .state import Action, Approval, ContainerFacts, Incident, TriageState


class NoReader:
    """For answering a paused run: everything after `decide` needs no container facts."""

    def inspect(self, name: str) -> ContainerFacts:
        raise RuntimeError("this run is past the read steps; nothing should read the container now")


class AlreadyAnswered(LookupError):
    pass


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


def notifier():
    """The configured channel (OPSAGENT_NOTIFY), ready to send, or None."""
    from . import notify as channels

    return channels.from_env()


def coder(explainer, incident: Incident):
    """The code_hint step (sources.py), for a live container when SOURCE_GIT_HOSTS is set; replays never read a
    repository. It asks the same models as the explanation."""
    if not incident.live:
        return None
    from .sources import hinter_from_env

    return hinter_from_env(getattr(explainer, "model", None))


def code_lines(result: dict) -> str:
    """The code hint, the lines it read and a proposed patch, for a report ("" when there are none)."""
    hint, refs = result.get("code_hint") or "", result.get("code_refs") or []
    lines = ([f"Code: {hint}"] if hint else []) + ([f"Read: {'; '.join(refs)}"] if refs else [])
    text = "\n\n" + "\n".join(lines) if lines else ""
    if result.get("patch"):
        from .patches import patch_block

        text += "\n\n" + patch_block(result["patch"])
        from .pullrequests import enabled

        if enabled() and result.get("live") and result.get("thread"):
            text += (f"\nTo open it as a draft pull request: the Open draft PR button (Teams bot), or docker compose "
                     f"run --rm pullrequest open-pr --thread '{result['thread']}' --by YOUR-NAME")
    return text


def tell(state: TriageState) -> None:
    """A run that stopped in `recover`: let the person know, if a channel is set up."""
    if n := notifier():
        n.report(f"{state.incident.container}: {state.outcome}")


def summary(out: TriageState, thread: str, waiting: bool) -> dict:
    return {
        "thread": thread,
        "container": out.incident.container,
        "host": out.incident.host,
        "live": out.incident.live,
        "category": out.diagnosis.category.value if out.diagnosis else None,
        "evidence": out.diagnosis.evidence if out.diagnosis else [],
        "explanation": out.explanation,
        "explained_by": out.explained_by,
        "code_hint": out.code_hint,
        "code_refs": out.code_refs,
        "patch": out.patch,
        "proposal": out.proposal.action.value if out.proposal else None,
        "reason": out.proposal.reason if out.proposal else "",
        "needs_approval": out.proposal.needs_approval if out.proposal else False,
        "status": "waiting for approval" if waiting else "stopped" if out.failed_step else "done",
        "approval": out.approval.model_dump() if out.approval else None,
        "outcome": out.outcome,
        "path": out.path,
    }


def saved(graph, thread: str) -> dict | None:
    snap = graph.get_state(config(thread))
    if not snap.values:
        return None
    return summary(TriageState.model_validate(snap.values), thread, snap.next == ("approve",))


def _stream(graph, start, cfg: dict, thread: str, checkpointed: bool) -> Iterator[Event]:
    last: dict | None = None
    paused = None
    # durability only applies with a checkpointer (LangGraph 1.2.25's stream() breaks if it's given one without)
    extra = {"durability": DURABILITY} if checkpointed else {}
    for mode, chunk in graph.stream(start, cfg, stream_mode=["updates", "values"], **extra):
        if mode == "values":
            last = chunk
            continue
        for node, update in chunk.items():
            if node == "__interrupt__":
                paused = update[0].value
                yield Paused(thread=thread, request=paused)
            else:
                path = (last or {}).get("path", []) + update.get("path", [])
                yield Step(thread=thread, node=node, path=path, detail=step_detail(node, update))
    if checkpointed:
        yield Done(thread=thread, summary=saved(graph, thread))
    else:
        yield Done(thread=thread, summary=summary(TriageState.model_validate(last), thread, waiting=False))


def triage(reader, incident: Incident, explainer, *, model: str = "none", thread: str | None = None,
           resume_only: bool = False, crash_at: str | None = None) -> Iterator[Event]:
    """Diagnose one container (or carry on a run that was cut off). Yields events; the last one is Done."""
    thread = thread or incident.thread_id
    with (postgres_saver(dsn()) if dsn() else nullcontext(None)) as cp:
        # A read-only host's incident gets no writer and is never paused for approval: it ends with the proposal as advice.
        graph = build_graph(reader, explainer, checkpointer=cp, crash_at=crash_at, on_recover=tell,
                            writer=None if incident.read_only else writer(),
                            ask_approval=False if incident.read_only else None, coder=coder(explainer, incident))
        cfg = tracing.run_config(thread, live=incident.live, model=model, kind="resume" if resume_only else "triage")
        if cp is None:
            for e in _stream(graph, TriageState(incident=incident), cfg, thread, checkpointed=False):
                if isinstance(e, Done):
                    notify(e.summary, graph, cfg)  # without checkpoints nothing waits, so this only reports
                yield e
            return
        snap = graph.get_state(cfg)
        if resume_only and not snap.values:
            yield Error(thread=thread, message=f"No saved run called {thread}.")
            return
        if not snap.values:
            events = _stream(graph, TriageState(incident=incident), cfg, thread, checkpointed=True)
        elif snap.next and snap.next != ("approve",):
            events = _stream(graph, None, cfg, thread, checkpointed=True)
        else:  # waiting or finished: shown as saved. A waiting run still says how to answer (the request isn't
            # sent twice); a finished escalation isn't announced again.
            s = saved(graph, thread)
            if s["status"] == "waiting for approval":
                notify(s, graph, cfg)
            yield Done(thread=thread, summary=s)
            return
        for e in events:
            if isinstance(e, Done):
                notify(e.summary, graph, cfg)
            yield e


def claim(thread: str, approval: Approval) -> bool:
    """The first answer for a paused run wins, whichever channel it came from."""
    import psycopg

    with psycopg.connect(dsn(), autocommit=True) as c:
        c.execute("""CREATE TABLE IF NOT EXISTS opsagent_answers (thread text PRIMARY KEY, decision text NOT NULL,
                     answered_by text NOT NULL, answered_at timestamptz NOT NULL DEFAULT now())""")
        r = c.execute("INSERT INTO opsagent_answers (thread, decision, answered_by) VALUES (%s, %s, %s) "
                      "ON CONFLICT (thread) DO NOTHING", (thread, approval.decision, approval.by))
        return r.rowcount == 1


def begin_answer(thread: str, approval: Approval) -> Iterator[Event]:
    """Checks now (raises LookupError if the run isn't waiting, AlreadyAnswered if someone answered first), then
    returns the stream of the resumed run."""
    stack = ExitStack()
    try:
        cp = stack.enter_context(postgres_saver(dsn()))
        graph = build_graph(NoReader(), checkpointer=cp, writer=writer(), on_recover=tell)
        snap = graph.get_state(config(thread))
        if snap.next != ("approve",):
            raise LookupError(f"{thread} isn't waiting for an approval")
        incident = TriageState.model_validate(snap.values).incident
        if incident.read_only:  # never paused in the first place; refuse rather than trust that
            raise LookupError(f"{thread} is on read-only host {incident.host}; nothing there can be approved")
        if not claim(thread, approval):
            raise AlreadyAnswered(f"{thread} was already answered")
        live = incident.live
        cfg = tracing.run_config(thread, live=live, model="none", kind="approve")
    except BaseException:
        stack.close()
        raise

    def events():
        with stack:
            yield from _stream(graph, Command(resume=approval.model_dump()), cfg, thread, checkpointed=True)

    return events()


def answer(thread: str, approval: Approval) -> dict:
    """Resume a paused run with a person's answer and return its summary. Used by `approve` and the chat bot."""
    last = None
    for e in begin_answer(thread, approval):
        last = e
    return last.summary


def notify(result: dict, graph, cfg) -> None:
    """Tell the person what needs them, once per run: an approval request, or, for a live container, a problem the
    agent hands to a person. `result["notified"]` says what happened."""
    n = notifier()
    if result["status"] == "waiting for approval":
        if n is None:
            result["notified"] = "no channel set up; answer with: opsagent approve --thread ... --decision approve|reject --by NAME"
            return
        from .notify.requests import PostgresStore

        request = graph.get_state(cfg).interrupts[0].value
        if not result["live"]:  # a replayed sample: the card says so, so nobody mistakes it for a real incident
            request = {**request, "test": True}
        result["notified"] = f"sent ({n.name})" if n.ask(request, PostgresStore(dsn())) else f"already sent ({n.name})"
    elif result["live"] and result["host"] and result["proposal"] not in (None, Action.NONE.value) and n is not None:
        # A read-only host: a report, never a request. Sent once per run (only fresh runs reach here).
        advice = {"restart": "restart it", "rollback": "roll it back", "escalate": "a person should look"}[result["proposal"]]
        _report(n, f"{result['host']}: {result['container']} ({(result['category'] or '').replace('_', ' ')})\n\n"
                   f"{result['explanation']}{code_lines(result)}\n\nSuggested: {advice}. {result['reason']}\n"
                   f"Read-only: nothing was changed.", result.get("thread"), pr=bool(result.get("patch")))
        result["notified"] = f"reported, read-only ({n.name})"
    elif result["live"] and result["proposal"] == Action.ESCALATE.value and n is not None:
        _report(n, f"{result['container']} needs a person: {result['reason']}\n\n{result['explanation']}{code_lines(result)}",
                result.get("thread"), pr=bool(result.get("patch")))
        result["notified"] = f"told a person ({n.name})"


def _report(n, text: str, thread: str, pr: bool = False) -> None:
    """A report about one live run. A channel that can hand runs to Hermes (Telegram with HERMES_WEBHOOK_* set) gets
    the thread and the request store, for its "Ask Hermes" button; the Teams bot gets the thread when the run has a
    proposed patch, for its "Open draft PR" button; the others just get the text."""
    if pr and thread and getattr(n, "name", "") == "teamsbot":
        n.report(text, pr_thread=thread)
    elif getattr(n, "handoff", None) and dsn():
        from .notify.requests import PostgresStore

        n.report(text, thread=thread, store=PostgresStore(dsn()))
    else:
        n.report(text)


def load_state(thread: str) -> TriageState | None:
    """A saved run's whole state (facts included), or None. For opening its patch as a pull request."""
    with postgres_saver(dsn()) as cp:
        snap = build_graph(NoReader(), checkpointer=cp).get_state(config(thread))
        return TriageState.model_validate(snap.values) if snap.values else None


def lookup(thread: str) -> dict | None:
    """A saved run's summary, or None. For the bot's "Ask Hermes" button."""
    with postgres_saver(dsn()) as cp:
        return saved(build_graph(NoReader(), checkpointer=cp), thread)
