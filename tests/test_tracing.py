"""What may leave the network: redaction, and which runs get a tracer at all."""

import os

import pytest

from opsagent import tracing


@pytest.mark.parametrize(("text", "gone", "kept"), [
    ("connect to 192.168.1.20:5432 failed", "192.168.1.20", "connect to"),
    ("dial tcp [fd7a:115c:a1e0::1]: refused", "fd7a:115c:a1e0::1", "dial tcp"),
    ("lease for aa:bb:cc:dd:ee:ff renewed", "aa:bb:cc:dd:ee:ff", "renewed"),
    ("GET https://kb.example.com/search 200", "kb.example.com", "GET"),
    ("ssh to box.tail1234.ts.net timed out", "tail1234.ts.net", "timed out"),
    ("mail from someone@example.org bounced", "someone@example.org", "bounced"),
    ("bot 1234567890:AAH-abcdefghijklmnopqrstuvwxyz0123 ready", "AAH-abcdefghijklmnopqrstuvwxyz0123", "ready"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi", "Authorization"),
    ("key=AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP", "key"),
    ("password=hunter2 rejected", "hunter2", "rejected"),
    ("reading /home/someone/notes.md", "/home/someone", "reading"),
    ("posting to https://prod-12.westus.logic.azure.com:443/workflows/0a1b2c/triggers/manual/paths/invoke?api-version=2016-06-01&sp=%2Ftriggers&sv=1.0&sig=Zx9_Qw-12345 failed",
     "workflows/0a1b2c", "failed"),
    ("posting to https://default1a2b.3c.environment.api.powerplatform.com:443/powerautomate/automations/direct/workflows/abc123/triggers/manual/paths/invoke?api-version=1&sig=Zx9_Qw-12345 ok",
     "abc123", "ok"),
    ("callback ...invoke?sv=1.0&sig=Zx9_Qw-12345abc", "Zx9_Qw-12345abc", "callback"),
])
def test_identifying_details_are_redacted(text, gone, kept):
    out = tracing.redact(text)
    assert gone not in out and kept in out


def test_the_evidence_the_traces_exist_for_survives():
    for line in ["Error: Cannot find module '/app/money-server.js'", "triage/family-app/2026-11-25T17:51Z",
                 "restarting, 6 restarts, last exit code 1", "Idempotency key 604bdf38fe4dfe01.",
                 "2026-11-25 17:51:00 worker started", "node:internal/modules/cjs/loader:1228"]:
        assert tracing.redact(line) == line


def test_redaction_reaches_nested_inputs():
    out = tracing.redact({"facts": {"logs": ["from 10.0.0.5", "ok"]}, "n": 3, "tags": ("host.lan",)})
    assert out == {"facts": {"logs": ["from [ip]", "ok"]}, "n": 3, "tags": ("[host]",)}


RAW = ["192.168.77.10", "nas.example.lan", "someone@example.org", "sk-test-ABCDEFGHIJKLMNOPQRSTUV0123456789"]


def probe_state():
    from opsagent.state import ContainerFacts, Incident, TriageState

    return TriageState(incident=Incident(container="probe-app", reported="probe"),
                       facts=ContainerFacts(status="exited", logs=[f"connecting to {RAW[0]}:5432 on {RAW[1]}",
                                                                   f"admin {RAW[2]} notified", f"token={RAW[3]}"]))


def test_the_run_state_is_redacted_too():
    """The graph's steps pass the state as a Pydantic object; it must not slip through as-is."""
    import json

    out = json.dumps(tracing.redact({"input": probe_state(), "nested": [probe_state()], "other": object()}), default=str)
    assert not [r for r in RAW if r in out]
    assert "[ip]" in out and "probe-app" in out


def test_what_the_tracer_would_send_is_redacted_for_every_step(monkeypatch):
    """End to end in-process: run the graph with the real LangChainTracer and record what its client would post."""
    import json

    from langchain_core.tracers.langchain import LangChainTracer

    from opsagent.graph import build_graph
    from opsagent.tools.docker_read import FixtureReader

    sent = []

    class Recording:
        """Stands in for langsmith.Client: applies the same hide_* functions tracing.client() configures."""

        def create_run(self, **run):
            sent.append(json.dumps([tracing.redact(run.get("inputs")), tracing.redact(run.get("outputs"))], default=str))

        def update_run(self, run_id, **run):
            sent.append(json.dumps([tracing.redact(run.get("inputs")), tracing.redact(run.get("outputs"))], default=str))

        def __getattr__(self, name):
            return lambda *a, **k: None

    s = probe_state()
    g = build_graph(FixtureReader({"facts": s.facts.model_dump(mode="json")}))
    g.invoke(s, {"callbacks": [LangChainTracer(client=Recording(), project_name="t")]})
    LangChainTracer(client=Recording()).wait_for_futures() if hasattr(LangChainTracer, "wait_for_futures") else None
    assert sent, "the tracer posted runs"
    assert not [r for blob in sent for r in RAW if r in blob]


def test_live_runs_are_never_traced_to_the_cloud(monkeypatch):
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-key-not-real")
    assert tracing.callbacks(live=True) == []
    assert len(tracing.callbacks(live=False)) == 1


def test_no_key_no_tracer(monkeypatch):
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    assert tracing.callbacks(live=False) == []


def test_automatic_unredacted_tracing_is_switched_off(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    tracing.disable_automatic_tracing()
    assert os.environ["LANGSMITH_TRACING"] == "false" and os.environ["LANGCHAIN_TRACING_V2"] == "false"


def test_every_run_carries_the_same_metadata(monkeypatch):
    monkeypatch.delenv("LANGSMITH_API_KEY", raising=False)
    cfg = tracing.run_config("triage/x/1", live=True, model="ollama:hermes-qwen38")
    assert cfg["configurable"] == {"thread_id": "triage/x/1"}
    assert cfg["metadata"]["environment"] == "live" and cfg["metadata"]["model"] == "ollama:hermes-qwen38"
    assert "env:live" in cfg["tags"] and cfg["callbacks"] == []
