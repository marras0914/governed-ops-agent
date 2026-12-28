"""`opsagent daily`: one status card a day in the chat channel, so a quiet channel means "all good", not "broken".

The card covers the runner (uptime, disk, memory), the stack (gateway, database), the read-only host if there is one
(its watched containers), a pm2 host if there is one (when an app is in trouble, each app's uptime, restarts and
healthcheck; the machine's uptime and whether its start-up tasks ran), the runs of the last 24 hours, and the model chain (a one-line probe that sends no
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
OK, LOOK = "✅", "⚠️"  # the mark on the title and on every line, so the card reads at a glance


@dataclass
class Item:
    label: str
    text: str
    ok: bool = True

    def line(self) -> str:
        # detail lines (a pm2 host's apps) follow the summary, each with its own mark (pm2_app_line)
        return f"{OK if self.ok else LOOK} {self.label}: {self.text}"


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


def local_tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("DAILY_TZ") or DEFAULT_TZ)


def _when(iso: str | None, tz: ZoneInfo) -> datetime | None:
    try:
        return datetime.fromisoformat(iso).astimezone(tz) if iso else None
    except ValueError:
        return None


# A scheduled task's last result, in words: 0 passed; these three aren't failures either (pm2_ops.TASK_OK)
TASK_WORDS = {0x41301: "running now", 0x41303: "never run", 0x41325: "queued"}


def task_text(t: dict, tz: ZoneInfo, verb: str = "passed") -> str:
    result, last = t.get("result"), _when(t.get("last_run"), tz)
    at = f" {last:%b %d %H:%M}" if last else ""
    if result in TASK_WORDS:
        return TASK_WORDS[result]
    if t.get("failed"):
        return f"failed{at} (result 0x{int(result):X})"
    return f"{verb}{at}" if result is not None else "never run"


def pm2_app_line(c: dict, now: datetime, tz: ZoneInfo, bad: bool = False) -> str:
    """One app under its host's summary: a dot, or the warning sign when it's one of the host's apps in trouble."""
    name, mark = c.get("name", "?"), LOOK if bad else "·"
    if c.get("missing"):
        return f"{mark} {name}: not running ({c.get('why') or 'gone'})"
    parts = []
    started = _when(c.get("started_at"), tz)
    if c.get("status") == "running" and started:
        parts.append(f"up {_duration((now - started).total_seconds())}")
    else:
        parts.append(c.get("status") or "?")
    n = int(c.get("restarts") or 0)
    parts.append(f"{n} restart{'s' if n != 1 else ''}")
    line = f"{mark} {name}: {', '.join(parts)}"
    if hc := c.get("healthcheck"):
        line += f"; healthcheck {task_text(hc, tz)}"
    return line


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
    # in trouble can be running too (unhealthy), so count the stopped ones directly rather than by subtraction
    if stopped := sum(c.get("status") != "running" and c not in trouble for c in watched):
        parts.append(f"{stopped} stopped cleanly")
    if trouble:
        names = ", ".join(f"{c['name']} ({'not running' if c.get('missing') else c.get('status')}"
                          f"{', ' + c['health'] if c.get('health') not in (None, 'none') else ''})" for c in trouble)
        parts.append(f"in trouble: {names}")
    else:
        parts.append("none in trouble")
    text = "; ".join(parts)
    # one line per app under the summary, only when one is in trouble: on a good day the summary says it all
    if trouble and all(c.get("kind") == "pm2" for c in containers):
        tz = local_tz()
        bad = {id(c) for c in trouble}  # the same test as the summary's "in trouble", so the marks always agree
        text += "".join("\n" + pm2_app_line(c, now, tz, id(c) in bad)
                        for c in sorted(containers, key=lambda c: c.get("name", "")))
    return Item(host, text, ok=not trouble)


def box_item(gw, host: str, now: datetime) -> Item:
    """A pm2 host's machine (its get_host tool): how long since it booted, and whether its start-up tasks ran after
    that boot. A task that failed, or ran before but not since the boot, needs a look; one never run doesn't."""
    info = gw.call(f"{host}_get_host", {})
    tz = local_tz()
    boot = _when(info.get("boot_time"), tz)
    text = f"up {_duration((now - boot).total_seconds())} (since {boot:%b %d %H:%M})" if boot else "boot time unknown"
    tasks, bad = [], False
    for t in info.get("startup_tasks") or []:
        stale = t.get("last_run") and t.get("result") not in TASK_WORDS and not t.get("since_boot", True)
        bad = bad or bool(t.get("failed") or stale)
        tasks.append(f"{t['task']} " + ("hasn't run since the boot" if stale and not t.get("failed") else task_text(t, tz, "ran")))
    if tasks:
        text += "; at start-up: " + ", ".join(tasks)
    return Item(f"{host} box", text, ok=not bad)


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
    """The last day's live runs. A run that found its container healthy isn't an incident: it's listed apart, as a
    run that found nothing wrong."""
    live = [s for s in summaries if s.get("live")]
    tests = len(summaries) - len(live)
    extra = f" (and {tests} test run{'s' if tests != 1 else ''})" if tests else ""

    def where(s: dict) -> str:
        return f"{s['host']}: {s['container']}" if s.get("host") else s["container"]

    incidents = [s for s in live if s.get("category") != "healthy"]
    fine = [s for s in live if s.get("category") == "healthy"]
    if incidents:
        text = f"{len(incidents)} incident{'s' if len(incidents) != 1 else ''}{extra}: " + "; ".join(
            f"{where(s)}, {(s.get('category') or '?').replace('_', ' ')}, proposal {s.get('proposal') or 'none'}, "
            f"{s.get('status')}" for s in incidents)
    else:
        text = f"quiet, no incidents{extra}"
    if fine:
        text += (f"{'.' if incidents else ';'} {len(fine)} run{'s' if len(fine) != 1 else ''} found nothing wrong "
                 f"({', '.join(where(s) for s in fine)})")
    open_ = [s for s in live if s.get("status") in ("waiting for approval", "stopped")]
    return Item("Last 24 h", text, ok=not open_)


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
    """The verdict first, then what needs a look, then everything that's fine: a glance at the top is enough."""
    bad = [i for i in items if not i.ok]
    verdict = (f"{LOOK} {len(bad)} thing{'s need' if len(bad) != 1 else ' needs'} a look" if bad
               else f"{OK} All good")
    title = f"{verdict} · {host_label} daily status"
    ordered = bad + [i for i in items if i.ok]
    return title + "\n\n" + "\n\n".join(i.line() for i in ordered) + "\n\nRead-only: this report changed nothing."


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
    pm2 = os.environ.get("OPSAGENT_PM2_HOST", "").strip()
    for h in hosts:
        checks.append((h, lambda h=h: remote_item(gw, h, policy, now)))
        if h == pm2:  # a pm2 host's machine too: uptime, and whether its start-up tasks ran
            checks.append((f"{h} box", lambda h=h: box_item(gw, h, now)))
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
