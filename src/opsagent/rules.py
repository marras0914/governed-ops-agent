"""The deterministic half: classification and policy. Plain functions, no model, fully tested.

The model never decides what to do. It explains; these rules decide what may be proposed, and (from week 2) the
gateway and a person decide whether it happens.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .state import Action, Category, ContainerFacts, Diagnosis, Incident, Proposal

# Log signatures: (name, kind, pattern). "code" means the app itself is broken (restarting can't fix it);
# "environment" means something around it is (a port, a dependency, permissions); "resource" means memory.
SIGNATURES: list[tuple[str, str, re.Pattern[str]]] = [
    ("missing_module", "code", re.compile(r"Cannot find module|ModuleNotFoundError|ImportError: No module", re.I)),
    ("schema_mismatch", "code", re.compile(r"no such (column|table)|relation \S+ does not exist|column \S+ does not exist", re.I)),
    ("app_error", "code", re.compile(r"\b(SyntaxError|TypeError|ReferenceError)\b|^Traceback \(most recent call last\)", re.I)),
    ("port_in_use", "environment", re.compile(r"address already in use|EADDRINUSE", re.I)),
    ("dependency_down", "environment", re.compile(r"ECONNREFUSED|connection refused|could not connect to", re.I)),
    ("permission", "environment", re.compile(r"permission denied|EACCES", re.I)),
    ("memory", "resource", re.compile(r"out of memory|heap out of memory|OOMKilled", re.I)),
]
KIND = {name: kind for name, kind, _ in SIGNATURES}
# Exit codes from a stop signal: something stopped the container on purpose (docker stop, a shutdown, Ctrl-C).
# 137 (SIGKILL) isn't here: without an OOM flag it's still most often the kernel's memory killer.
STOPPED_BY_SIGNAL = {130: "SIGINT", 143: "SIGTERM"}


ALWAYS_PROTECTED = "opsagent-*"  # the agent's own stack: it never restarts itself, whatever a site's policy says


class Policy(BaseModel):
    """What the agent may propose. Protected containers are only ever handed to a person."""

    model_config = ConfigDict(extra="forbid")  # a misspelled setting in a policy file is an error, not ignored

    # Databases, the DNS filter, and the agent's own stack.
    protected: list[str] = Field(default_factory=lambda: ["*postgres*", "*mariadb*", "*mysql*", "*redis*", "*db*", "*adguard*",
                                                          ALWAYS_PROTECTED])
    recent_hours: int = Field(24, ge=1)  # recreated this recently counts as "just changed"
    crash_loop_restarts: int = Field(3, ge=1)
    # Which containers the watcher looks at, by image (patterns like "yourorg/*"). Empty means all of them.
    # A shared host can be limited to one team's apps: the others are never triaged or reported.
    watch_images: list[str] = Field(default_factory=list)
    # Where an image's code lives when its labels don't say: image pattern -> repository URL (sources.py). The commit
    # still comes from the image's labels; without one, the default branch is read and the card says so.
    sources: dict[str, str] = Field(default_factory=dict)

    @field_validator("sources")
    @classmethod
    def _clean_sources(cls, v: dict[str, str]) -> dict[str, str]:
        return {k.strip().lower(): u.strip() for k, u in v.items() if k.strip() and u.strip()}

    @field_validator("protected")
    @classmethod
    def _keep_own_stack(cls, v: list[str]) -> list[str]:
        v = [p.strip().lower() for p in v if p.strip()]
        return v if ALWAYS_PROTECTED in v else [*v, ALWAYS_PROTECTED]

    @field_validator("watch_images")
    @classmethod
    def _clean_patterns(cls, v: list[str]) -> list[str]:
        return [p.strip().lower() for p in v if p.strip()]


def load_policy(path: str | None = None) -> Policy:
    """The site's policy: a JSON file (OPSAGENT_POLICY, e.g. config/policy.json) or the built-in default. A file that's
    set but missing or invalid stops the process: running with the wrong protected list is worse than not running."""
    path = path if path is not None else os.environ.get("OPSAGENT_POLICY", "")
    if not path:
        return Policy()
    try:
        with open(path, encoding="utf-8") as f:
            return Policy.model_validate(json.load(f))
    except (OSError, ValueError) as e:
        raise SystemExit(f"OPSAGENT_POLICY={path}: {type(e).__name__}: {e}") from None


DEFAULT_POLICY = load_policy()  # read once per process: the agent, the API, the watcher and each docker-ops server


def match_signatures(lines: list[str]) -> list[str]:
    """Which known signatures appear in the logs, in SIGNATURES order, each once."""
    found = []
    for name, _, pattern in SIGNATURES:
        if any(pattern.search(line) for line in lines):
            found.append(name)
    return found


def classify(facts: ContainerFacts, policy: Policy = DEFAULT_POLICY, now: datetime | None = None) -> Diagnosis:
    """Put the observations in one category, first match wins. The order is the point: memory before crash loop
    (an OOM loop is a memory problem), crash loop before unhealthy, and healthy only when nothing else applies."""
    now = facts.observed_at or now or datetime.now(UTC)
    sigs = match_signatures(facts.logs)
    recent = bool(facts.created_at and now - facts.created_at <= timedelta(hours=policy.recent_hours))
    ev: list[str] = []
    if facts.created_at:
        ev.append(f"recreated {humanize(now - facts.created_at)} ago" if recent else f"running since {facts.created_at:%Y-%m-%d}")

    if not facts.exists:
        cat = Category.MISSING
        ev.insert(0, f"not running: {facts.health_detail}" if facts.health_detail else "no container by that name")
    elif facts.oom_killed or facts.exit_code == 137 or "memory" in sigs:
        cat = Category.OUT_OF_MEMORY
        ev.insert(0, "killed for using too much memory" if facts.oom_killed or facts.exit_code == 137 else "logs mention running out of memory")
    elif facts.status == "restarting" or facts.restart_count >= policy.crash_loop_restarts:
        cat = Category.CRASH_LOOP
        ev.insert(0, f"restarting, {facts.restart_count} restarts, last exit code {facts.exit_code}")
    elif facts.health == "unhealthy":
        cat = Category.UNHEALTHY
        ev.insert(0, f"unhealthy: {facts.health_detail}" if facts.health_detail else "health check failing")
    elif facts.status in ("exited", "dead") and facts.exit_code not in (0, None):
        cat = Category.EXITED_ERROR
        signal = STOPPED_BY_SIGNAL.get(facts.exit_code)
        ev.insert(0, f"exited with code {facts.exit_code}" + (f" (stopped by {signal})" if signal else ""))
    elif facts.status == "running" and facts.health in ("healthy", "none"):
        cat = Category.HEALTHY
        ev.insert(0, "running" + (" and healthy" if facts.health == "healthy" else ""))
    else:
        cat = Category.UNKNOWN
        ev.insert(0, f"status {facts.status or 'unknown'}, health {facts.health}")
    if sigs:
        ev.append("log signatures: " + ", ".join(sigs))
    if facts.logs_before_start:
        ev.append("its logs are all from before its last start, so they were left out")
    return Diagnosis(category=cat, signatures=sigs, recent_change=recent, evidence=ev)


def is_watched(image: str, policy: Policy = DEFAULT_POLICY) -> bool:
    """Whether the watcher looks at a container with this image (Policy.watch_images; empty: every one)."""
    return not policy.watch_images or any(fnmatch((image or "").lower(), p) for p in policy.watch_images)


def is_protected(container: str, policy: Policy = DEFAULT_POLICY) -> bool:
    return any(fnmatch(container.lower(), p) for p in policy.protected)


def is_failed_healthcheck(facts: ContainerFacts) -> bool:
    """A running pm2 app whose <app>-healthcheck scheduled task failed (pm2_ops.health's wording). The process is up;
    the task tests something else, often the job's work (did its input arrive: some don't on holidays), which a
    restart doesn't change."""
    return (facts.image.startswith("pm2:") and facts.status == "running"
            and facts.health_detail.startswith("its scheduled task"))


def decide(incident: Incident, dx: Diagnosis, facts: ContainerFacts, policy: Policy = DEFAULT_POLICY) -> Proposal:
    """The smallest safe proposal. Anything the agent can't fix safely goes to a person."""
    kinds = {KIND[s] for s in dx.signatures}
    if dx.category is Category.HEALTHY:
        return Proposal(action=Action.NONE, reason="Running and healthy; nothing to do.")
    if is_protected(incident.container, policy):
        return Proposal(action=Action.ESCALATE, reason="Protected container (a database or family data): a person handles it.")
    if dx.category is Category.MISSING:
        return Proposal(action=Action.ESCALATE, reason="The container doesn't exist, so there's nothing to restart.")
    if dx.category is Category.OUT_OF_MEMORY:
        return Proposal(action=Action.ESCALATE, reason="Out of memory: it needs a memory limit or a fix, not a restart.")
    if "environment" in kinds:
        which = next(s for s in dx.signatures if KIND[s] == "environment")
        return Proposal(action=Action.ESCALATE, reason=f"Something around it is wrong ({which.replace('_', ' ')}); restarting this container won't fix that.")
    broke_after_change = dx.recent_change and ("code" in kinds or dx.category is Category.CRASH_LOOP)
    if broke_after_change:
        if facts.previous_image:
            return Proposal(action=Action.ROLLBACK, reason=f"It broke right after being recreated; roll back to {facts.previous_image}.")
        return Proposal(action=Action.ESCALATE, reason="It broke right after a change, but there's no previous image to roll back to.")
    if "code" in kinds:
        return Proposal(action=Action.ESCALATE, reason="The app itself is failing without a recent change; restarting won't fix code.")
    if dx.category is Category.EXITED_ERROR and facts.exit_code in STOPPED_BY_SIGNAL:
        return Proposal(action=Action.ESCALATE, reason=f"It was stopped ({STOPPED_BY_SIGNAL[facts.exit_code]}), probably on purpose; "
                                                       "starting it again is a person's call.")
    if dx.category is Category.UNHEALTHY and is_failed_healthcheck(facts):
        return Proposal(action=Action.ESCALATE, reason="The app is running but its healthcheck failed; a restart won't change what "
                                                       "the healthcheck tests, so a person should check that.")
    if dx.category in (Category.UNHEALTHY, Category.EXITED_ERROR):
        return Proposal(action=Action.RESTART, reason="Hung or stopped without a recent change or a code error; a restart is the smallest fix.")
    return Proposal(action=Action.ESCALATE, reason="Not a pattern the agent handles; a person should look.")


def humanize(delta: timedelta) -> str:
    s = int(delta.total_seconds())
    if s < 120:
        return f"{s} seconds"
    if s < 7200:
        return f"{s // 60} minutes"
    if s < 172800:
        return f"{s // 3600} hours"
    return f"{s // 86400} days"
