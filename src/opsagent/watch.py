"""The trigger: poll an engine through the gateway and triage containers in trouble, as live incidents.

In trouble means restarting, unhealthy, or exited with an error code within the last hour. Not:
  - a clean exit (0) or a deliberate stop (SIGTERM 143, SIGINT 130): someone's decision, not an incident
  - an exited swarm task whose service already runs a replacement: swarm handled it
  - an exit older than an hour: old news, not something happening now

One run per incident: a container that was recreated within the last day is keyed by its creation time (a bad deploy
is one incident, however long it crash-loops); one that went bad long after it started is keyed by the day. Runs are
checkpointed, so polling again only shows the saved run; the person is told once (runs.notify).

`--host leo` watches a read-only host through its own read tools (leo_list_containers...): its incidents are
diagnosed and reported, never acted on (docs/SECURITY.md). `--remote` is the host in OPSAGENT_REMOTE_HOST, `--pm2` the
pm2 host in OPSAGENT_PM2_HOST, whose apps the gateway shows as containers (mcp_server/pm2_ops.py).
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime, timedelta

from . import runs
from .explain import ModelExplainer
from .rules import DEFAULT_POLICY, STOPPED_BY_SIGNAL, Policy, is_watched
from .state import Incident

RECENT = timedelta(hours=24)
RECENT_EXIT = timedelta(hours=1)


def _parse(ts: str) -> datetime | None:
    """Docker's timestamps carry nanoseconds; Python takes microseconds."""
    if not ts:
        return None
    ts = re.sub(r"(\.\d{6})\d+", r"\1", ts.replace("Z", "+00:00"))
    return datetime.fromisoformat(ts)


def replaced_services(containers: list[dict]) -> set[str]:
    return {c["swarm_service"] for c in containers if c.get("swarm_service") and c.get("status") == "running"}


def in_trouble(c: dict, now: datetime | None = None, replaced: set[str] = frozenset()) -> bool:
    if c.get("status") == "restarting" or c.get("health") == "unhealthy":
        return True
    code = c.get("exit_code")
    if c.get("status") not in ("exited", "dead") or code in (None, 0) or code in STOPPED_BY_SIGNAL:
        return False
    if c.get("swarm_service") in replaced:
        return False
    finished = _parse(c.get("finished_at", ""))
    return not (finished and now and now - finished > RECENT_EXIT)


def watched(c: dict, policy: Policy = DEFAULT_POLICY) -> bool:
    """Policy.watch_images picks Docker images; a pm2 host's apps are all watched (the host decides what pm2 runs)."""
    return c.get("kind") == "pm2" or is_watched(c.get("image", ""), policy)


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


def incident_for(c: dict, created_at: str | None, now: datetime, host: str = "") -> Incident:
    why = c["status"] if c.get("health") in (None, "none") else f"{c['status']}, {c['health']}"
    return Incident(container=c["name"], reported=f"watch: {why}", started=started_for(created_at, now), live=True,
                    host=host)


def check(gw, explain_factory=ModelExplainer, now: datetime | None = None, log=print, host: str = "",
          policy: Policy = DEFAULT_POLICY) -> list[dict]:
    """One pass: triage every watched container in trouble (Policy.watch_images). Returns the summaries."""
    from .events import Done, Error
    from .tools.gateway import GatewayReader, tool_prefix

    now = now or datetime.now(UTC)
    reader = GatewayReader(gw, host)
    containers = reader.list()
    replaced = replaced_services(containers)
    out = []
    for c in containers:
        if not watched(c, policy) or not in_trouble(c, now, replaced):
            continue
        created = gw.call(f"{tool_prefix(host)}get_container", {"name": c["name"]}).get("created_at")
        incident = incident_for(c, created, now, host)
        explainer = explain_factory()  # one per run: it records which model answered
        for e in runs.triage(reader, incident, explainer, model=getattr(explainer, "name", "none")):
            if isinstance(e, Done):
                out.append(e.summary)
                log(f"watch: {incident.thread_id}: {e.summary['status']}, proposal {e.summary['proposal']}")
            elif isinstance(e, Error):
                log(f"watch: {incident.thread_id}: {e.message}")
    return out


def watch(every: int = 60, once: bool = False, host: str = "", log=lambda m: print(m, flush=True)) -> int:
    gw = runs.gateway()
    if gw is None:
        log("watch: set CORDON_URL; the watcher only reaches containers through the gateway.")
        return 2
    log(f"watch: checking {host or 'the local engine'} every {every} s" + (" (read-only)" if host else "")
        + (f", images {', '.join(DEFAULT_POLICY.watch_images)} only (pm2 apps: all)" if DEFAULT_POLICY.watch_images else ""))
    while True:
        try:
            check(gw, log=log, host=host)
        except Exception as e:  # a gateway or tunnel hiccup must not kill the watcher; it tries again next round
            log(f"watch: check failed: {type(e).__name__}: {e}")
        if once:
            return 0
        time.sleep(every)
