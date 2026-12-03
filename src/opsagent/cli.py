"""`opsagent triage`: run the graph once and print what it found and would propose. It never changes anything."""

from __future__ import annotations

import argparse
import json
import sys

from .explain import ModelExplainer, plain
from .graph import build_graph
from .state import Incident, TriageState
from .tools.docker_read import DockerReader, FixtureReader


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="opsagent")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("triage", help="diagnose one container (read-only)")
    src = t.add_mutually_exclusive_group(required=True)
    src.add_argument("--fixture", help="replay a recorded incident (tests/fixtures/*.json)")
    src.add_argument("--container", help="a container on the Docker engine in DOCKER_HOST")
    t.add_argument("--no-model", action="store_true", help="plain explanation instead of the local model")
    a = ap.parse_args(argv)

    if a.fixture:
        data = json.load(open(a.fixture, encoding="utf-8"))
        reader, incident = FixtureReader(data), Incident.model_validate(data["incident"])
    else:
        reader, incident = DockerReader(), Incident(container=a.container, reported="manual run")
    graph = build_graph(reader, plain if a.no_model else ModelExplainer())
    out = TriageState.model_validate(graph.invoke(TriageState(incident=incident)))
    json.dump({
        "container": out.incident.container,
        "category": out.diagnosis.category.value,
        "evidence": out.diagnosis.evidence,
        "explanation": out.explanation,
        "proposal": out.proposal.action.value,
        "reason": out.proposal.reason,
        "needs_approval": out.proposal.needs_approval,
        "path": out.path,
    }, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
