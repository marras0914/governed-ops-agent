"""Typed events from a run, as the API streams them (server-sent events) and the CLI prints them.

    step     a node finished: its name, the path so far, and what it decided (category, proposal, outcome...)
    paused   the run waits for a person; `request` is what they need to decide
    done     the run stopped (finished, rejected, or stopped in `recover`); `summary` is the final state
    error    the run couldn't continue (an unexpected failure outside the graph's own recovery)
"""

from __future__ import annotations

import json
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field


class Step(BaseModel):
    type: Literal["step"] = "step"
    thread: str
    node: str
    path: list[str]
    detail: dict = Field(default_factory=dict)


class Paused(BaseModel):
    type: Literal["paused"] = "paused"
    thread: str
    request: dict


class Done(BaseModel):
    type: Literal["done"] = "done"
    thread: str
    summary: dict


class Error(BaseModel):
    type: Literal["error"] = "error"
    thread: str
    message: str


Event = Annotated[Union[Step, Paused, Done, Error], Field(discriminator="type")]


def sse(event: BaseModel) -> str:
    """One server-sent event."""
    return f"event: {event.type}\ndata: {json.dumps(event.model_dump(mode='json'))}\n\n"


# What each node's update says, in a step event: enough to follow the run, without the raw logs.
def step_detail(node: str, update: dict) -> dict:
    d = {}
    if (dx := update.get("diagnosis")) is not None:
        d |= {"category": dx.category.value, "evidence": dx.evidence}
    if update.get("explanation"):
        d["explanation"] = update["explanation"]
        d["explained_by"] = update.get("explained_by", "")
    if (p := update.get("proposal")) is not None:
        d |= {"proposal": p.action.value, "reason": p.reason, "needs_approval": p.needs_approval}
    if (a := update.get("approval")) is not None:
        d["approval"] = a.model_dump()
    for k in ("outcome", "error", "failed_step"):
        if update.get(k):
            d[k] = update[k]
    if (f := update.get("facts")) is not None:
        d |= {"status": f.status, "exists": f.exists}
    return d
