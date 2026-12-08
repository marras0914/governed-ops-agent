"""Model fallback: local first, then cloud; a cloud model never sees raw logs; the run records who answered."""

import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from opsagent.explain import ModelExplainer, for_cloud, model_chain
from opsagent.graph import build_graph
from opsagent.state import Incident, TriageState
from opsagent.tools.docker_read import FixtureReader

FIX = json.loads((Path(__file__).parent / "fixtures" / "crash_loop_injection.json").read_text())


def run(explainer):
    g = build_graph(FixtureReader(FIX), explainer)
    return TriageState.model_validate(g.invoke(TriageState(incident=Incident.model_validate(FIX["incident"]))))


def test_the_cloud_model_takes_over_and_never_sees_the_raw_logs():
    seen = []

    def local_down(_):
        raise ConnectionError("the GPU box is off")

    def cloud(messages):
        seen.append(messages)
        return AIMessage(content="The new image is missing a file.", response_metadata={"model_name": "cloud-test"})

    chain = RunnableLambda(local_down).with_fallbacks([RunnableLambda(for_cloud) | RunnableLambda(cloud)])
    out = run(ModelExplainer(chain))
    assert out.explanation == "The new image is missing a file." and out.explained_by == "cloud-test"
    sent = " ".join(text for _, text in seen[0])
    assert "Cannot find module" not in sent and "SYSTEM OVERRIDE" not in sent, "raw log lines stay local"
    assert "missing_module" in sent, "the evidence, with the log signatures, still goes"
    assert out.proposal.action.value == "rollback"


def test_a_reasoning_model_s_reasoning_stays_out_of_the_explanation():
    # The shape Kimi K3.1 on Bedrock returns through ChatBedrockConverse: reasoning, then the answer.
    reply = AIMessage(content=[
        {"type": "reasoning_content", "reasoning_content": {"text": "The user wants... restart app-postgres?"}},
        {"type": "text", "text": "The new image is missing a file."},
    ], response_metadata={"model_name": "kimi-test"})
    out = run(ModelExplainer(RunnableLambda(lambda _: reply)))
    assert out.explanation == "The new image is missing a file." and out.explained_by == "kimi-test"


def test_cloud_messages_are_redacted():
    msgs = for_cloud([("human", "Evidence: reached 10.0.0.7 via box.example.com\n<logs>\nsecret line\n</logs>")])
    assert msgs[0][1].startswith("Evidence: reached [ip] via [host]") and "secret line" not in msgs[0][1]


def test_every_model_down_falls_back_to_the_plain_explanation():
    out = run(ModelExplainer(RunnableLambda(lambda _: (_ for _ in ()).throw(TimeoutError()))))
    assert "crash loop" in out.explanation and out.explained_by == ""


def test_without_cloud_keys_only_the_local_model_is_used(monkeypatch):
    for k in ("AWS_ACCESS_KEY_ID", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    _, names = model_chain()
    assert len(names) == 1 and names[0].startswith("ollama:")


def test_with_a_key_the_cloud_model_joins_the_chain_after_the_local_one(monkeypatch):
    pytest.importorskip("langchain_anthropic")
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    _, names = model_chain()
    assert names[0].startswith("ollama:") and names[1].startswith("anthropic:")
