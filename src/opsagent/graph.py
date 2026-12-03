"""The triage graph.

    START -> gather -> classify --healthy--> report -> END
                          |
                          +--problem--> explain -> decide --no write--> END
                                                     |
                                                     +--restart / rollback--> approve --yes--> act -> END
                                                                                  |
                                                                                  +--no--> closed -> END

Every route is a conditional edge in code. The model runs only in `explain`, and only when something is wrong.
`approve` pauses the run with interrupt() until a person answers (Telegram or the CLI); the answer is checked against
the Approval schema and anything else counts as a reject. Pausing needs a checkpointer, so without one the graph
stops after `decide` (a diagnosis only). `act` doesn't change anything yet: week 2 adds the write tools behind the
gateway; for now it records what it would do and the idempotency key that will stop a replay from doing it twice.

`crash_at` exists for the resume test: the process dies (no cleanup, like kill -9) as that step starts.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from typing import Callable, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from .explain import Explainer, plain
from .rules import DEFAULT_POLICY, Policy, classify, decide
from .state import Action, Approval, Category, Proposal, TriageState
from .tools.docker_read import ContainerReader

VERB = {Action.RESTART: "restart", Action.ROLLBACK: "roll back"}


def route_after_classify(state: TriageState) -> Literal["report", "explain"]:
    return "report" if state.diagnosis.category is Category.HEALTHY else "explain"


def idempotency_key(state: TriageState) -> str:
    """One key per incident and action: a resumed or repeated run can't do the same write twice."""
    return hashlib.sha256(f"{state.incident.thread_id}|{state.proposal.action.value}".encode()).hexdigest()[:16]


def approval_request(state: TriageState) -> dict:
    """What the person sees before deciding. Plain data: it's stored in the checkpoint and sent to Telegram."""
    return {
        "thread": state.incident.thread_id,
        "container": state.incident.container,
        "category": state.diagnosis.category.value,
        "evidence": state.diagnosis.evidence,
        "explanation": state.explanation,
        "action": state.proposal.action.value,
        "reason": state.proposal.reason,
    }


def build_graph(reader: ContainerReader, explainer: Explainer = plain, policy: Policy = DEFAULT_POLICY,
                clock: Callable[[], datetime] = lambda: datetime.now(UTC), checkpointer=None, crash_at: str | None = None,
                ask_approval: bool | None = None):
    ask = checkpointer is not None if ask_approval is None else ask_approval

    def step(name: str, fn):
        if name != crash_at:
            return fn

        def dies(s):
            os._exit(9)

        return dies

    def gather(s: TriageState):
        return {"facts": reader.inspect(s.incident.container), "path": ["gather"]}

    def classify_node(s: TriageState):
        return {"diagnosis": classify(s.facts, policy, now=clock()), "path": ["classify"]}

    def report(s: TriageState):
        return {"explanation": f"{s.incident.container} is running and healthy.",
                "proposal": Proposal(action=Action.NONE, reason="Running and healthy; nothing to do."), "path": ["report"]}

    def explain(s: TriageState):
        return {"explanation": explainer(s), "path": ["explain"]}

    def decide_node(s: TriageState):
        return {"proposal": decide(s.incident, s.diagnosis, s.facts, policy), "path": ["decide"]}

    def route_after_decide(s: TriageState) -> Literal["approve", "__end__"]:
        return "approve" if ask and s.proposal.needs_approval else END

    def approve(s: TriageState):
        answer = interrupt(approval_request(s))  # the run is saved and stops here until someone answers
        try:
            a = Approval.model_validate(answer)
        except ValidationError:
            a = Approval(decision="reject", by="system", reason="The answer wasn't a valid approve or reject, so nothing was done.")
        return {"approval": a, "path": ["approve"]}

    def route_after_approve(s: TriageState) -> Literal["act", "closed"]:
        return "act" if s.approval.decision == "approve" else "closed"

    def act(s: TriageState):
        verb = VERB[s.proposal.action]
        return {"outcome": f"Approved by {s.approval.by}. Would {verb} {s.incident.container} now; the write tools arrive "
                           f"in week 2. Idempotency key {idempotency_key(s)}.", "path": ["act"]}

    def closed(s: TriageState):
        why = f": {s.approval.reason}" if s.approval.reason else ""
        return {"outcome": f"Rejected by {s.approval.by}{why}. Nothing was changed.", "path": ["closed"]}

    g = StateGraph(TriageState)
    for name, fn in [("gather", gather), ("classify", classify_node), ("report", report), ("explain", explain),
                     ("decide", decide_node), ("approve", approve), ("act", act), ("closed", closed)]:
        g.add_node(name, step(name, fn))
    g.add_edge(START, "gather")
    g.add_edge("gather", "classify")
    g.add_conditional_edges("classify", route_after_classify, {"report": "report", "explain": "explain"})
    g.add_edge("explain", "decide")
    g.add_edge("report", END)
    g.add_conditional_edges("decide", route_after_decide, {"approve": "approve", END: END})
    g.add_conditional_edges("approve", route_after_approve, {"act": "act", "closed": "closed"})
    g.add_edge("act", END)
    g.add_edge("closed", END)
    return g.compile(checkpointer=checkpointer)
