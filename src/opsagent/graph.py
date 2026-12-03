"""The triage graph.

    START -> gather -> classify --healthy--> report -> END
                          |
                          +--problem--> explain -> decide -> END

Every route is a conditional edge in code. The model runs only in `explain`, and only when something is wrong.
Days 3 and 4 add a Postgres checkpointer (pass `checkpointer=`); days 5 to 7 add an approval interrupt after decide.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Callable, Literal

from langgraph.graph import END, START, StateGraph

from .explain import Explainer, plain
from .rules import DEFAULT_POLICY, Policy, classify, decide
from .state import Action, Category, Proposal, TriageState
from .tools.docker_read import ContainerReader


def route_after_classify(state: TriageState) -> Literal["report", "explain"]:
    return "report" if state.diagnosis.category is Category.HEALTHY else "explain"


def build_graph(reader: ContainerReader, explainer: Explainer = plain, policy: Policy = DEFAULT_POLICY,
                clock: Callable[[], datetime] = lambda: datetime.now(UTC), checkpointer=None):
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

    g = StateGraph(TriageState)
    g.add_node("gather", gather)
    g.add_node("classify", classify_node)
    g.add_node("report", report)
    g.add_node("explain", explain)
    g.add_node("decide", decide_node)
    g.add_edge(START, "gather")
    g.add_edge("gather", "classify")
    g.add_conditional_edges("classify", route_after_classify, {"report": "report", "explain": "explain"})
    g.add_edge("explain", "decide")
    g.add_edge("report", END)
    g.add_edge("decide", END)
    return g.compile(checkpointer=checkpointer)
