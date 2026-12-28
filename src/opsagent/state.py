"""Typed state for the triage graph.

Everything the graph knows is in TriageState. Nodes return partial updates; `path` is appended to (a reducer), so a
finished run carries its own trajectory, which the tests assert on.
"""

from __future__ import annotations

import operator
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, Field


class Incident(BaseModel):
    """What started the run: which container, what the trigger saw, and when the problem started (the trigger's own
    timestamp, so the same incident always maps to the same run)."""

    container: str
    reported: str = ""
    started: str = ""  # ISO time the trigger first saw the problem
    live: bool = False  # a real container (True) or a replayed fixture; only live incidents are ever written to
    host: str = ""  # "" for the engine behind the gateway's write tools; a name (e.g. "leo") for a read-only host

    @property
    def read_only(self) -> bool:
        """Incidents on a named host are diagnosed and reported, never acted on."""
        return bool(self.host)

    @property
    def thread_id(self) -> str:
        """One checkpointed run per incident: the same container and start time always resume the same thread."""
        where = f"{self.host}/" if self.host else ""
        return f"triage/{where}{self.container}/{self.started or 'manual'}"


class ContainerFacts(BaseModel):
    """What the read-only tools found. No judgment here, only observations."""

    exists: bool = True
    status: str = ""  # running, restarting, exited, created, paused, dead
    exit_code: int | None = None
    restart_count: int = 0
    health: str = "none"  # healthy, unhealthy, starting, none
    health_detail: str = ""  # why, when the reader knows more than "unhealthy" (a pm2 host: which check failed)
    oom_killed: bool = False
    image: str = ""
    previous_image: str | None = None  # what a rollback would go back to, if anything
    created_at: datetime | None = None  # when the container was last (re)created
    observed_at: datetime | None = None
    logs: list[str] = Field(default_factory=list)  # the last lines, oldest first; untrusted text
    # The reader knows every log line predates the current run (a pm2 app's error log, not written since it started):
    # they can't explain what's wrong now, so they're not read at all
    logs_before_start: bool = False
    # Where the image was built from, from its labels (sources.py); "" when the image doesn't say.
    source_repo: str = ""  # the repository URL, without any user name or password
    source_commit: str = ""  # the exact commit


class Category(StrEnum):
    HEALTHY = "healthy"
    MISSING = "missing"
    OUT_OF_MEMORY = "out_of_memory"
    CRASH_LOOP = "crash_loop"
    UNHEALTHY = "unhealthy"
    EXITED_ERROR = "exited_error"
    UNKNOWN = "unknown"


class Diagnosis(BaseModel):
    """What the rules concluded, with the evidence they used."""

    category: Category
    signatures: list[str] = Field(default_factory=list)  # matched log signatures, e.g. "missing_module"
    recent_change: bool = False  # recreated within the policy's window
    evidence: list[str] = Field(default_factory=list)  # short facts, for the person and the explanation


class Action(StrEnum):
    NONE = "none"
    RESTART = "restart"
    ROLLBACK = "rollback"
    ESCALATE = "escalate"  # hand it to a person; the agent changes nothing


WRITE_ACTIONS = frozenset({Action.RESTART, Action.ROLLBACK})


class Proposal(BaseModel):
    """What the policy allows the agent to propose. Writes always need a person's approval."""

    action: Action
    reason: str

    @property
    def needs_approval(self) -> bool:
        return self.action in WRITE_ACTIONS


class Approval(BaseModel):
    """A person's answer to a proposed write. Anything that doesn't fit this shape counts as a reject."""

    decision: Literal["approve", "reject"]
    by: str = Field(min_length=1, max_length=80)
    reason: str = Field(default="", max_length=500)


class TriageState(BaseModel):
    incident: Incident
    facts: ContainerFacts | None = None
    diagnosis: Diagnosis | None = None
    explanation: str = ""
    explained_by: str = ""  # the model that wrote the explanation ("" when it's the plain fallback)
    code_hint: str = ""  # where in the image's source the error points, and why (sources.py); "" when not looked up
    code_refs: list[str] = Field(default_factory=list)  # the source lines read for it: repo path:line @ commit
    patch: str = ""  # a proposed fix as a checked unified diff (patches.py), for a person to read; never applied
    proposal: Proposal | None = None
    approval: Approval | None = None
    outcome: str = ""  # what happened after the decision
    error: str = ""  # a step that failed (a tool refused, timed out or broke); the run goes to `recover`
    failed_step: str = ""
    path: Annotated[list[str], operator.add] = Field(default_factory=list)
