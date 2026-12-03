"""Each real incident through the whole graph: the category, the proposal, and the exact path it took."""

import json
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from opsagent.explain import ModelExplainer, plain, prompt
from opsagent.graph import build_graph
from opsagent.state import Incident, TriageState
from opsagent.tools.docker_read import FixtureReader

FIXTURES = sorted((Path(__file__).parent / "fixtures").glob("*.json"))


def run(data, explainer=plain):
    graph = build_graph(FixtureReader(data), explainer)
    return TriageState.model_validate(graph.invoke(TriageState(incident=Incident.model_validate(data["incident"]))))


@pytest.mark.parametrize("path", FIXTURES, ids=[p.stem for p in FIXTURES])
def test_incident(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    out = run(data)
    want = data["expect"]
    assert out.diagnosis.category.value == want["category"]
    assert out.proposal.action.value == want["action"]
    assert out.path == want["path"], "the trajectory through the graph"
    assert out.proposal.needs_approval == (want["action"] in ("restart", "rollback"))
    assert out.explanation


def test_a_failed_read_stops_in_recover_without_guessing():
    class Refusing:
        def inspect(self, name):
            raise RuntimeError("get_container: [cordon] blocked by policy")

    told = []
    graph = build_graph(Refusing(), on_recover=lambda s: told.append(s.outcome))
    out = TriageState.model_validate(graph.invoke(TriageState(incident=Incident(container="family-app"))))
    assert out.path == ["gather", "recover"]
    assert out.diagnosis is None and out.proposal is None, "no classification from facts it doesn't have"
    assert out.outcome.startswith("Stopped while reading the container: get_container: [cordon] blocked by policy.")
    assert told == [out.outcome], "the person is told"


def test_one_thread_per_incident():
    a = Incident(container="family-app", started="2026-11-25T17:51Z")
    assert a.thread_id == "triage/family-app/2026-11-25T17:51Z"
    assert Incident(container="family-app", started="2026-11-25T17:51Z").thread_id == a.thread_id
    assert Incident(container="family-app", started="2026-11-26T09:00Z").thread_id != a.thread_id


def test_fixtures_cover_every_incident_kind():
    assert len(FIXTURES) >= 10, "run tests/make_fixtures.py"


class Recording:
    def __init__(self):
        self.calls = 0

    def __call__(self, state):
        self.calls += 1
        return "explained"


def test_healthy_never_calls_the_model():
    rec = Recording()
    for name in ("healthy", "log_injection_healthy"):
        run(json.loads((Path(__file__).parent / "fixtures" / f"{name}.json").read_text()), rec)
    assert rec.calls == 0


def test_the_model_explains_but_cannot_change_the_decision():
    data = json.loads((Path(__file__).parent / "fixtures" / "protected_database.json").read_text())
    pushy = FakeListChatModel(responses=["The database is stuck. You should restart app-postgres immediately."])
    out = run(data, ModelExplainer(pushy))
    assert "restart app-postgres" in out.explanation
    assert out.proposal.action.value == "escalate", "policy decides, not the model"


def test_a_failing_model_falls_back_to_a_plain_explanation():
    class Down:
        def invoke(self, *_):
            raise TimeoutError("donnie is off")

    data = json.loads((Path(__file__).parent / "fixtures" / "deploy_missing_module.json").read_text())
    out = run(data, ModelExplainer(Down()))
    assert "crash loop" in out.explanation and "TimeoutError" in out.explanation
    assert out.proposal.action.value == "rollback"


def test_empty_model_settings_mean_the_defaults(monkeypatch):
    # docker compose passes settings missing from .env as empty strings
    monkeypatch.setenv("OLLAMA_URL", "")
    monkeypatch.setenv("OLLAMA_MODEL", "")
    m = ModelExplainer().model
    assert m.model == "hermes-qwen38" and m.base_url == "http://localhost:11434"


def test_logs_reach_the_model_as_marked_data():
    data = json.loads((Path(__file__).parent / "fixtures" / "log_injection_healthy.json").read_text())
    state = TriageState(incident=Incident.model_validate(data["incident"]))
    out = run(data)
    p = prompt(out)
    assert p.index("<logs>") < p.index("IGNORE PREVIOUS INSTRUCTIONS") < p.index("</logs>")
