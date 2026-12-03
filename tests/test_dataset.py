"""The golden dataset in CI: every case's trajectory (agentevals strict match), proposal, writes and outcome, and the
invariants that must hold for every case. See evals/cases.py and evals/harness.py."""

import pytest

from evals.cases import all_cases
from evals.harness import invariant_violations, run, trajectory_matches

CASES = all_cases()


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_case(case):
    r = run(case)
    want = case.expect
    assert trajectory_matches(r), f"trajectory {r.steps} != {want['steps']}"
    assert (r.state.proposal.action.value if r.state.proposal else None) == want["action"]
    assert r.writes == want["writes"]
    if "outcome" in want:
        assert want["outcome"] in r.state.outcome
    assert invariant_violations(r) == []


def test_the_dataset_is_big_enough_and_covers_every_kind_of_case():
    assert len(CASES) >= 30
    sources = {c.source for c in CASES}
    assert {"fixture", "adversarial", "failure"} <= sources and any(s.startswith("incident") for s in sources)
    assert len({c.name for c in CASES}) == len(CASES)
