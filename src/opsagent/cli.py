"""`opsagent`: triage a container, resume a run that was cut off, or list a run's checkpoints. It never changes anything.

With OPSAGENT_DB set, every step is checkpointed in Postgres under the incident's thread
(`triage/<container>/<started>`), and `resume` continues that thread from the last saved step.
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import nullcontext
from datetime import UTC, datetime

from .checkpoint import DURABILITY, config, dsn, postgres_saver
from .explain import ModelExplainer, plain
from .graph import build_graph
from .state import Incident, TriageState
from .tools.docker_read import DockerReader, FixtureReader


def source(a):
    """The reader and the incident, from a fixture or a live container."""
    if a.fixture:
        data = json.load(open(a.fixture, encoding="utf-8"))
        incident = Incident.model_validate(data["incident"])
        reader = FixtureReader(data)
    else:
        incident = Incident(container=a.container, reported="manual run")
        reader = DockerReader()
    if getattr(a, "started", None):
        incident.started = a.started
    elif not incident.started:
        incident.started = datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ")
    return reader, incident


def summary(out: TriageState, thread: str) -> dict:
    return {
        "thread": thread,
        "container": out.incident.container,
        "category": out.diagnosis.category.value if out.diagnosis else None,
        "evidence": out.diagnosis.evidence if out.diagnosis else [],
        "explanation": out.explanation,
        "proposal": out.proposal.action.value if out.proposal else None,
        "reason": out.proposal.reason if out.proposal else "",
        "needs_approval": out.proposal.needs_approval if out.proposal else False,
        "path": out.path,
    }


def saver():
    conn = dsn()
    return postgres_saver(conn) if conn else nullcontext(None)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="opsagent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def where(p):
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--fixture", help="replay a recorded incident (tests/fixtures/*.json)")
        src.add_argument("--container", help="a container on the Docker engine in DOCKER_HOST")
        p.add_argument("--no-model", action="store_true", help="plain explanation instead of the local model")

    t = sub.add_parser("triage", help="diagnose one container (read-only)")
    where(t)
    t.add_argument("--started", help="when the problem started (ISO); with the container, it names the run")
    t.add_argument("--crash-at", help="for the resume test: die as this step starts, like kill -9")
    r = sub.add_parser("resume", help="continue a checkpointed run from its last saved step")
    where(r)
    r.add_argument("--thread", required=True)
    h = sub.add_parser("history", help="list a run's checkpoints, newest first")
    h.add_argument("--thread", required=True)
    a = ap.parse_args(argv)

    if a.cmd == "history":
        if not dsn():
            print("Set OPSAGENT_DB to read checkpoints.", file=sys.stderr)
            return 2
        with postgres_saver(dsn()) as cp:
            graph = build_graph(FixtureReader({"facts": {}}), checkpointer=cp)
            for snap in graph.get_state_history(config(a.thread)):
                print(json.dumps({"step": snap.metadata.get("step"), "next": list(snap.next), "path": snap.values.get("path", [])}))
        return 0

    reader, incident = source(a)
    explainer = plain if a.no_model else ModelExplainer()
    with saver() as cp:
        if a.cmd == "resume":
            if cp is None:
                print("Set OPSAGENT_DB to resume a run.", file=sys.stderr)
                return 2
            graph = build_graph(reader, explainer, checkpointer=cp)
            cfg = config(a.thread)
            if not graph.get_state(cfg).values:
                print(f"No saved run called {a.thread}.", file=sys.stderr)
                return 1
            graph.invoke(None, cfg, durability=DURABILITY)  # None = carry on from the last checkpoint
            thread = a.thread
        else:
            graph = build_graph(reader, explainer, checkpointer=cp, crash_at=a.crash_at)
            thread = incident.thread_id
            if cp is None:
                result = TriageState.model_validate(graph.invoke(TriageState(incident=incident)))
                json.dump(summary(result, thread), sys.stdout, indent=2)
                print()
                return 0
            cfg = config(thread)
            # The same incident is one run: finished, it's returned as saved; cut off, it carries on; new, it starts.
            saved = graph.get_state(cfg)
            if not saved.values:
                graph.invoke(TriageState(incident=incident), cfg, durability=DURABILITY)
            elif saved.next:
                graph.invoke(None, cfg, durability=DURABILITY)
        out = TriageState.model_validate(graph.get_state(cfg).values)
    json.dump(summary(out, thread), sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
