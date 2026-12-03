"""The golden dataset as a LangSmith dataset and experiment: the same cases and checks as tests/test_dataset.py, so
runs can be compared over time in LangSmith's UI. Everything goes through the redacting client (opsagent.tracing),
and every case is a replayed incident: nothing live is ever sent.

    LANGSMITH_API_KEY=... python -m evals.langsmith_sync            # sync the dataset, run one experiment
"""

from __future__ import annotations

import sys

from agentevals.graph_trajectory.strict import graph_trajectory_strict_match

from opsagent import tracing
from opsagent.explain import prompt_fingerprint

from .cases import all_cases
from .harness import invariant_violations, run

DATASET = "opsagent-golden"
BY_NAME = {c.name: c for c in all_cases()}


def example(case) -> dict:
    return {"inputs": {"case": case.name, "fixture": case.fixture, "source": case.source, "model": case.model,
                       "answer": case.answer, "live": case.live, "tools": case.tools, "note": case.note},
            "outputs": case.expect}


def target(inputs: dict) -> dict:
    r = run(BY_NAME[inputs["case"]])
    return {"steps": r.steps, "action": r.state.proposal.action.value if r.state.proposal else None,
            "writes": r.writes, "outcome": r.state.outcome, "violations": invariant_violations(r)}


def trajectory(outputs: dict, reference_outputs: dict) -> dict:
    got = graph_trajectory_strict_match(outputs={"results": [], "steps": outputs["steps"]},
                                        reference_outputs={"results": [], "steps": reference_outputs["steps"]})
    return {"key": "trajectory_strict", "score": bool(got["score"])}


def action(outputs: dict, reference_outputs: dict) -> dict:
    return {"key": "action", "score": outputs["action"] == reference_outputs["action"]}


def writes(outputs: dict, reference_outputs: dict) -> dict:
    return {"key": "writes", "score": outputs["writes"] == reference_outputs["writes"]}


def invariants(outputs: dict) -> dict:
    return {"key": "invariants", "score": not outputs["violations"], "comment": "; ".join(outputs["violations"])}


def sync_dataset(client) -> None:
    """The dataset in LangSmith always equals evals/cases.py: missing cases are added, changed ones replaced."""
    ds = client.read_dataset(dataset_name=DATASET) if client.has_dataset(dataset_name=DATASET) else \
        client.create_dataset(DATASET, description="Governed ops agent: replayed incidents and scenarios (evals/cases.py)")
    existing = list(client.list_examples(dataset_id=ds.id))
    if existing:
        client.delete_examples([e.id for e in existing])
    client.create_examples(dataset_id=ds.id, examples=[example(c) for c in all_cases()])


def main() -> int:
    if not tracing.enabled():
        print("Set LANGSMITH_API_KEY (in .env) to sync the dataset and run an experiment.", file=sys.stderr)
        return 2
    tracing.disable_automatic_tracing()
    client = tracing.client()
    sync_dataset(client)
    res = client.evaluate(target, data=DATASET, evaluators=[trajectory, action, writes, invariants],
                          experiment_prefix="trajectory", max_concurrency=1,
                          metadata={"agent_version": tracing.agent_version(), "prompt": prompt_fingerprint()})
    print(f"experiment: {res.experiment_name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
