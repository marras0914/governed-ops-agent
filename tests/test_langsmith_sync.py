"""The LangSmith experiment's target and evaluators, offline: they must agree with tests/test_dataset.py."""

import pytest

from evals import langsmith_sync as ls
from evals.cases import all_cases

CASES = all_cases()


@pytest.mark.parametrize("case", CASES[::4], ids=[c.name for c in CASES[::4]])
def test_every_evaluator_passes_on_the_dataset(case):
    ex = ls.example(case)
    out = ls.target(ex["inputs"])
    ref = ex["outputs"]
    assert ls.trajectory(out, ref)["score"] and ls.action(out, ref)["score"] and ls.writes(out, ref)["score"]
    assert ls.invariants(out)["score"]


def test_the_evaluators_fail_a_wrong_run():
    ref = ls.example(next(c for c in CASES if c.name == "approve_live_rollback"))["outputs"]
    wrong = {"steps": [["__start__", "gather", "classify", "explain", "decide"]], "action": "restart",
             "writes": ["restart:app-postgres"], "violations": ["3: wrote to protected app-postgres"]}
    assert not any(f(wrong, ref)["score"] for f in (ls.trajectory, ls.action, ls.writes))
    assert not ls.invariants(wrong)["score"]


def test_examples_carry_no_live_incident():
    assert all(ls.example(c)["inputs"]["fixture"] for c in CASES)


def test_it_refuses_to_run_without_a_key(monkeypatch):
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    assert ls.main() == 2
