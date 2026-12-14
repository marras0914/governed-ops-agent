"""The triage graph.

    START -> gather --fails--> recover -> END
               |
               +-> classify --healthy--> report -> END
                      |
                      +--problem--> explain -> decide --no write--> END
                                                 |
                                                 +--restart / rollback--> approve --yes--> act --fails--> recover -> END
                                                                              |              |
                                                                              +--no--> closed  +-> END

Every route is a conditional edge in code. The model runs only in `explain`, and only when something is wrong.
`approve` pauses the run with interrupt() until a person answers (Telegram or the CLI); the answer is checked against
the Approval schema and anything else counts as a reject. Pausing needs a checkpointer, so without one the graph
stops after `decide` (a diagnosis only).

`act` carries out the approved action through the gateway (`writer`, see tools/gateway.py) with the run's idempotency
key, so a replayed `act` can't do it twice; with no writer it only records what it would do. A tool that's refused,
times out or breaks in `gather` or `act` sends the run to `recover`, which says where it stopped and changes nothing.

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
        **({"code_hint": state.code_hint, "code_refs": state.code_refs} if state.code_hint or state.code_refs else {}),
        **({"patch": state.patch} if state.patch else {}),
    }


def build_graph(reader: ContainerReader, explainer: Explainer = plain, policy: Policy = DEFAULT_POLICY,
                clock: Callable[[], datetime] = lambda: datetime.now(UTC), checkpointer=None, crash_at: str | None = None,
                ask_approval: bool | None = None, writer: Callable[[str, str, str], dict] | None = None,
                on_recover: Callable[[TriageState], None] | None = None,
                coder: Callable[[TriageState], tuple] | None = None):
    ask = checkpointer is not None if ask_approval is None else ask_approval

    def step(name: str, fn):
        if name != crash_at:
            return fn

        def dies(s):
            os._exit(9)

        return dies

    def gather(s: TriageState):
        try:
            return {"facts": reader.inspect(s.incident.container), "path": ["gather"]}
        except Exception as e:  # a refused or failed read: stop cleanly in `recover` rather than crash the run
            return {"error": str(e), "failed_step": "gather", "path": ["gather"]}

    def route_after_gather(s: TriageState) -> Literal["classify", "recover"]:
        return "recover" if s.error else "classify"

    def classify_node(s: TriageState):
        return {"diagnosis": classify(s.facts, policy, now=clock()), "path": ["classify"]}

    def report(s: TriageState):
        return {"explanation": f"{s.incident.container} is running and healthy.",
                "proposal": Proposal(action=Action.NONE, reason="Running and healthy; nothing to do."), "path": ["report"]}

    def explain(s: TriageState):
        text = explainer(s)
        out = {"explanation": text, "explained_by": getattr(explainer, "last_model", ""), "path": ["explain"]}
        if coder is not None:  # the code the error points to (sources.py): a hint for the person, never a decision;
            try:              # with patches on, also a proposed diff (patches.py), shown and never applied
                hint, refs, *patch = coder(s)
                out["code_hint"], out["code_refs"] = hint, refs
                if patch and patch[0]:
                    out["patch"] = patch[0]
            except Exception:
                pass
        return out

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
        verb, key = VERB[s.proposal.action], idempotency_key(s)
        if writer is None or not s.incident.live:
            why = "a replayed incident" if not s.incident.live else "no gateway set up"
            return {"outcome": f"Approved by {s.approval.by}. Would {verb} {s.incident.container} now ({why}, so nothing "
                               f"was changed). Idempotency key {key}.", "path": ["act"]}
        try:
            r = writer(s.proposal.action.value, s.incident.container, key)
        except Exception as e:
            return {"error": str(e), "failed_step": "act", "path": ["act"]}
        again = " (already done earlier under the same key; not repeated)" if r.get("already_done") else ""
        return {"outcome": f"Approved by {s.approval.by}. {r.get('message', 'Done.')}{again} Idempotency key {key}.", "path": ["act"]}

    def route_after_act(s: TriageState) -> Literal["recover", "__end__"]:
        return "recover" if s.error else END

    def closed(s: TriageState):
        why = f": {s.approval.reason}" if s.approval.reason else ""
        return {"outcome": f"Rejected by {s.approval.by}{why}. Nothing was changed.", "path": ["closed"]}

    def recover(s: TriageState):
        where = {"gather": "reading the container", "act": "carrying out the approved action"}.get(s.failed_step, s.failed_step)
        out = {"outcome": f"Stopped while {where}: {s.error}. Nothing more was done; a person should look.", "path": ["recover"]}
        if on_recover:
            try:
                on_recover(s.model_copy(update=out))
            except Exception:
                pass  # telling the person is best effort; the outcome is saved either way
        return out

    g = StateGraph(TriageState)
    for name, fn in [("gather", gather), ("classify", classify_node), ("report", report), ("explain", explain),
                     ("decide", decide_node), ("approve", approve), ("act", act), ("closed", closed), ("recover", recover)]:
        g.add_node(name, step(name, fn))
    g.add_edge(START, "gather")
    g.add_conditional_edges("gather", route_after_gather, {"classify": "classify", "recover": "recover"})
    g.add_conditional_edges("classify", route_after_classify, {"report": "report", "explain": "explain"})
    g.add_edge("explain", "decide")
    g.add_edge("report", END)
    g.add_conditional_edges("decide", route_after_decide, {"approve": "approve", END: END})
    g.add_conditional_edges("approve", route_after_approve, {"act": "act", "closed": "closed"})
    g.add_conditional_edges("act", route_after_act, {"recover": "recover", END: END})
    g.add_edge("closed", END)
    g.add_edge("recover", END)
    return g.compile(checkpointer=checkpointer)
