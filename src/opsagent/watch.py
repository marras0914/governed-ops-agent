"""The trigger: poll the engine through the gateway and triage containers in trouble, as live incidents.

In trouble means restarting, unhealthy, or exited with an error code. Not a clean exit (0) or a deliberate stop
(SIGTERM 143, SIGINT 130): those are someone's decision, not an incident.

One run per incident: a container that was recreated within the last day is keyed by its creation time (a bad deploy
is one incident, however long it crash-loops); one that went bad long after it started is keyed by the day. Runs are
checkpointed, so polling again only shows the saved run; the person is told once (runs.notify).
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

from . import runs
from .explain import ModelExplainer
from .rules import STOPPED_BY_SIGNAL
from .state import Incident

RECENT = timedelta(hours=24)


def in_trouble(c: dict) -> bool:
    if c.get("status") == "restarting" or c.get("health") == "unhealthy":
        return True
    code = c.get("exit_code")
    return c.get("status") in ("exited", "dead") and code not in (None, 0) and code not in STOPPED_BY_SIGNAL


def started_for(created: datetime | str | None, now: datetime) -> str:
    """The incident key for a live container: its creation time if it was recreated within the last day, else the
    day. The watcher, the API and the CLI all use this, so one breakage is one run whoever notices it first."""
    if isinstance(created, str):
        created = datetime.fromisoformat(created)
    return f"{created:%Y-%m-%dT%H:%MZ}" if created and now - created <= RECENT else f"{now:%Y-%m-%d}"


def live_incident(reader, name: str, reported: str, now: datetime | None = None) -> Incident:
    """A live incident keyed like the watcher's (reads the container once for its creation time)."""
    created = reader.inspect(name).created_at
    return Incident(container=name, reported=reported, started=started_for(created, now or datetime.now(UTC)), live=True)


def incident_for(c: dict, created_at: str | None, now: datetime) -> Incident:
    why = c["status"] if c.get("health") in (None, "none") else f"{c['status']}, {c['health']}"
    return Incident(container=c["name"], reported=f"watch: {why}", started=started_for(created_at, now), live=True)


def check(gw, explain_factory=ModelExplainer, now: datetime | None = None, log=print) -> list[dict]:
    """One pass: triage every container in trouble. Returns the summaries."""
    from .events import Done, Error
    from .tools.gateway import GatewayReader

    now = now or datetime.now(UTC)
    out = []
    for c in gw.call("list_containers", {}):
        if not in_trouble(c):
            continue
        incident = incident_for(c, gw.call("get_container", {"name": c["name"]}).get("created_at"), now)
        explainer = explain_factory()  # one per run: it records which model answered
        for e in runs.triage(GatewayReader(gw), incident, explainer, model=getattr(explainer, "name", "none")):
            if isinstance(e, Done):
                out.append(e.summary)
                log(f"watch: {incident.thread_id}: {e.summary['status']}, proposal {e.summary['proposal']}")
            elif isinstance(e, Error):
                log(f"watch: {incident.thread_id}: {e.message}")
    return out


def watch(every: int = 60, once: bool = False, log=lambda m: print(m, flush=True)) -> int:
    gw = runs.gateway()
    if gw is None:
        log("watch: set CORDON_URL; the watcher only reaches containers through the gateway.")
        return 2
    log(f"watch: checking every {every} s")
    while True:
        try:
            check(gw, log=log)
        except Exception as e:  # a gateway hiccup must not kill the watcher; it tries again next round
            log(f"watch: check failed: {type(e).__name__}: {e}")
        if once:
            return 0
        time.sleep(every)
