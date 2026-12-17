"""`opsagent daily`: one status card a day in the chat channel, so a quiet channel means "all good", not "broken".

The card covers the runner (uptime, disk, memory), the stack (gateway, database), the read-only host if there is one
(its watched containers), the runs of the last 24 hours, and the model chain (a one-line probe that sends no
container data). Every item is best effort: one that can't be checked becomes a line that says so, and the card still
goes out. Only reads; nothing is restarted. No secrets, URLs or log lines go in the card.

`daily` sleeps until the next DAILY_AT (default 07:30) in DAILY_TZ (default America/Chicago) and posts, every day;
`daily --once` posts one card now.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as clock_time
from typing import Callable
from zoneinfo import ZoneInfo

DEFAULT_AT = "07:30"
DEFAULT_TZ = "America/Chicago"
PROBE_TIMEOUT = 90  # seconds; the chain tries the local model first, then the cloud fallbacks
DISK_WARN = 90  # % used
MEM_WARN = 10  # % available


@dataclass
class Item:
    label: str
    text: str
    ok: bool = True

    def line(self) -> str:
        return f"{self.label}: {self.text}" + ("" if self.ok else " (needs a look)")


# ---- when ----

def parse_at(at: str) -> clock_time:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", at.strip())
    if not m:
        raise ValueError(f"DAILY_AT={at!r}: use HH:MM, 24-hour (e.g. 07:30)")
    return clock_time(int(m[1]), int(m[2]))


def settings() -> tuple[clock_time, ZoneInfo]:
    return parse_at(os.environ.get("DAILY_AT") or DEFAULT_AT), ZoneInfo(os.environ.get("DAILY_TZ") or DEFAULT_TZ)


def next_run(now: datetime, at: clock_time, tz: ZoneInfo) -> datetime:
    """The next time the local clock in `tz` reads `at`, strictly after `now`, in UTC. DST is the zone's business:
    07:30 stays 07:30 local, so its UTC time moves by an hour twice a year."""
    local = now.astimezone(tz)
    day = local.date()
    while True:
        # Through UTC and back: a time the clock skips (spring forward) lands just after the gap
        candidate = datetime.combine(day, at, tzinfo=tz).astimezone(UTC)
        if candidate > now:
            return candidate
        day += timedelta(days=1)


# ---- what ----

def _duration(seconds: float) -> str:
    d, rest = divmod(int(seconds), 86400)
    return f"{d} d {rest // 3600} h" if d else f"{rest // 3600} h {rest % 3600 // 60} min"


def runner(proc: str = "/proc", root: str = "/") -> Item:
    with open(f"{proc}/uptime") as f:
        up = float(f.read().split()[0])
    mem = {}
    with open(f"{proc}/meminfo") as f:
        for line in f:
            key, _, value = line.partition(":")
            mem[key] = int(value.split()[0]) * 1024  # kB
    du = shutil.disk_usage(root)
    used = 100 * du.used / du.total if du.total else 0
    avail, total = mem.get("MemAvailable", 0), mem.get("MemTotal", 0)
    avail_pct = 100 * avail / total if total else 0
    gb = 1024 ** 3
    return Item("Runner", f"up {_duration(up)}; disk {used:.0f}% used; memory {avail / gb:.1f} of {total / gb:.1f} GB "
                          f"available", ok=used < DISK_WARN and avail_pct > MEM_WARN)


def gateway_item(gw) -> Item:
    if gw is None:
        return Item("Gateway", "not set up (CORDON_URL)", ok=False)
    return Item("Gateway", f"answers ({len(gw.list_tools())} tools)")


def database_item(dsn: str | None) -> Item:
    if not dsn:
        return Item("Database", "not set up (OPSAGENT_DB)", ok=False)
    import psycopg

    try:
        with psycopg.connect(dsn, connect_timeout=5) as c:
            c.execute("SELECT 1")
    except Exception as e:  # the message could carry the DSN, password and all
        return Item("Database", f"doesn't answer ({type(e).__name__})", ok=False)
    return Item("Database", "answers")


def remote_item(gw, host: str, policy, now: datetime) -> Item:
    from .tools.gateway import GatewayReader
    from .watch import in_trouble, replaced_services, watched as is_watched

    containers = GatewayReader(gw, host).list()
    replaced = replaced_services(containers)
    watched = [c for c in containers if is_watched(c, policy)]
    running = sum(c.get("status") == "running" for c in watched)
    trouble = [c for c in watched if in_trouble(c, now, replaced)]
    if containers and all(c.get("kind") == "pm2" for c in containers):
        parts = [f"{len(containers)} pm2 apps: {running} running"]
    else:
        scope = f"watched ({', '.join(policy.watch_images)})" if policy.watch_images else "watched (all)"
        parts = [f"{len(containers)} containers, {len(watched)} {scope}: {running} running"]
    if stopped := len(watched) - running - len(trouble):
        parts.append(f"{stopped} stopped cleanly")
    if trouble:
        names = ", ".join(f"{c['name']} ({'not running' if c.get('missing') else c.get('status')}"
                          f"{', ' + c['health'] if c.get('health') not in (None, 'none') else ''})" for c in trouble)
        parts.append(f"in trouble: {names}")
    else:
        parts.append("none in trouble")
    return Item(host, "; ".join(parts), ok=not trouble)


RECENT_THREADS = """
    SELECT thread_id FROM checkpoints
    WHERE checkpoint_ns = '' AND thread_id LIKE 'triage/%%'
    GROUP BY thread_id
    HAVING max((checkpoint ->> 'ts')::timestamptz) > %s
    ORDER BY max((checkpoint ->> 'ts')::timestamptz) DESC
"""


def recent_runs(dsn: str, since: datetime) -> list[dict]:
    """The runs with a step in the window, as their saved summaries (runs.saved), newest first."""
    from . import runs
    from .checkpoint import postgres_saver
    from .graph import build_graph

    with postgres_saver(dsn) as cp:
        threads = [r["thread_id"] for r in cp.conn.execute(RECENT_THREADS, (since,)).fetchall()]
        graph = build_graph(runs.NoReader(), checkpointer=cp)
        return [s for t in threads if (s := runs.saved(graph, t)) is not None]


def runs_item(summaries: list[dict]) -> Item:
    live = [s for s in summaries if s.get("live")]
    tests = len(summaries) - len(live)
    extra = f" (and {tests} test run{'s' if tests != 1 else ''})" if tests else ""
    if not live:
        return Item("Last 24 h", f"quiet, no incidents{extra}")
    lines = []
    for s in live:
        where = f"{s['host']}: " if s.get("host") else ""
        lines.append(f"{where}{s['container']}, {(s.get('category') or '?').replace('_', ' ')}, "
                     f"proposal {s.get('proposal') or 'none'}, {s.get('status')}")
    open_ = [s for s in live if s.get("status") in ("waiting for approval", "stopped")]
    return Item("Last 24 h", f"{len(live)} incident{'s' if len(live) != 1 else ''}{extra}: " + "; ".join(lines),
                ok=not open_)


def model_probe(timeout: float = PROBE_TIMEOUT) -> str:
    """One tiny call through the model chain, with nothing from any container in it. Returns the model that answered."""
    from .explain import answered_by, model_chain

    chain, names = model_chain()
    pool = ThreadPoolExecutor(1)
    try:
        reply = pool.submit(chain.invoke, [("human", "Reply with the single word OK.")]).result(timeout=timeout)
    finally:
        pool.shutdown(wait=False)
    return answered_by(reply) or names[0]


def model_item(probe: Callable[[], str]) -> Item:
    start = time.monotonic()
    try:
        who = probe()
    except Exception as e:
        return Item("Model", f"no model answered ({type(e).__name__}); alerts go out with plain explanations", ok=False)
    return Item("Model", f"{who} answered in {time.monotonic() - start:.1f} s")


# ---- the card ----

def safely(label: str, fn: Callable[[], Item | None]) -> Item | None:
    try:
        return fn()
    except Exception as e:  # one broken check must not stop the card
        return Item(label, f"couldn't check ({type(e).__name__})", ok=False)


def status_text(items: list[Item], host_label: str) -> str:
    bad = sum(not i.ok for i in items)
    title = f"{host_label} daily status: " + ("all good" if not bad else f"{bad} thing{'s' if bad != 1 else ''} need a look")
    return title + "\n\n" + "\n\n".join(i.line() for i in items) + "\n\nRead-only: this report changed nothing."


def build(gw=None, host: str | list[str] = "", dsn: str | None = None, policy=None, probe: Callable[[], str] | None = None,
          now: datetime | None = None, proc: str = "/proc", root: str = "/") -> str:
    from .rules import DEFAULT_POLICY

    now = now or datetime.now(UTC)
    policy = policy or DEFAULT_POLICY
    hosts = [host] if isinstance(host, str) and host else list(host or [])
    checks: list[tuple[str, Callable[[], Item | None]]] = [
        ("Runner", lambda: runner(proc, root)),
        ("Gateway", lambda: gateway_item(gw)),
        ("Database", lambda: database_item(dsn)),
    ]
    for h in hosts:
        checks.append((h, lambda h=h: remote_item(gw, h, policy, now)))
    if dsn:
        checks.append(("Last 24 h", lambda: runs_item(recent_runs(dsn, now - timedelta(hours=24)))))
    checks.append(("Model", lambda: model_item(probe or model_probe)))
    items = [i for label, fn in checks if (i := safely(label, fn)) is not None]
    return status_text(items, " + ".join(hosts) or "opsagent")


def post_once(log=print) -> int:
    from . import runs
    from .checkpoint import dsn

    n = runs.notifier()
    if n is None:
        log("daily: no chat channel is set up (OPSAGENT_NOTIFY)")
        return 1
    from .tools.gateway import watched_hosts

    n.report(build(gw=runs.gateway(), host=watched_hosts(), dsn=dsn()))
    log(f"daily: status card sent ({n.name})")
    return 0


def daily(once: bool = False, log=lambda m: print(m, flush=True), sleep=time.sleep,
          now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    at, tz = settings()  # a bad DAILY_AT or DAILY_TZ stops here, before any waiting
    if once:
        return post_once(log)
    while True:
        when = next_run(now(), at, tz)
        log(f"daily: next status card at {when.astimezone(tz):%Y-%m-%d %H:%M %Z}")
        sleep(max(0.0, (when - now()).total_seconds()))
        try:
            post_once(log)
        except Exception as e:  # a failed post must not kill the loop; tomorrow's card tries again
            log(f"daily: couldn't send the card: {type(e).__name__}")
