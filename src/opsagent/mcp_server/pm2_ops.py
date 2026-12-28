"""pm2-ops: a read-only MCP server for a host that runs its apps with pm2 instead of Docker (Windows or Linux).

Cordon launches it (stdio) with a prefix, like the read-only docker-ops for a production host, and it offers the same
three read tools under the same names: <host>_list_containers, <host>_get_container, <host>_get_logs. So the watcher,
the triage graph and the daily card treat a pm2 app like a container on a read-only host: diagnosed and reported, never
acted on. A fourth read tool, <host>_get_host, tells the daily card when the machine booted and whether its start-up
tasks ran. There are no write tools here at all.

It reaches the host over SSH with a key the host pins to one script (deploy/pm2/opsagent-pm2-read.js, through
command="..." in authorized_keys), which answers only `list`, `host` and `logs NAME LINES`. Two layers, each enough on its own:
this server has no write tools, and the key can't run anything but that script. docs/pm2-hosts.md.

How a pm2 app maps onto a container:
  online                       running (restarting, if pm2 restarted it in the last few minutes)
  launching, waiting restart   restarting
  errored                      exited with its exit code (1 if pm2 has none): it crashed and pm2 gave up
  stopped, stopping            exited, code 0: someone stopped it, a decision rather than an incident
  saved (pm2 save) but gone    exited, code -1, and get_container says it doesn't exist; also every saved app when
                               the pm2 daemon isn't running (nothing crashed, so pm2 itself says nothing: the app is just gone)
  health                       unhealthy when its <app>-healthcheck scheduled task last failed, or when it wrote to its
                               error log in the last 15 minutes; else none
The source repository and commit come from pm2's own record of the app's git checkout.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import UTC, datetime, timedelta

from ..tools.docker_read import LOG_LINES

SSH_TIMEOUT = 40  # seconds: the host runs pm2 jlist and reads its scheduled tasks
RECENT_RESTART = timedelta(minutes=5)
ERROR_LOG_WINDOW = timedelta(minutes=15)
# Scheduled task results that aren't a failure: 0 ok, 0x41301 running now, 0x41303 never run, 0x41325 queued
TASK_OK = {0, 0x41301, 0x41303, 0x41325}
MISSING_CODE = -1


class Pm2Error(RuntimeError):
    """The host didn't answer, or answered something that isn't the read script's JSON."""


def ssh_runner(user: str, host: str, key: str, known_hosts: str):
    """A function that sends one request to the host's read script and returns its JSON."""

    def run(*request: str) -> dict:
        cmd = ["ssh", "-i", key, "-l", user, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
               "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}", "-o", "ConnectTimeout=10",
               host, *request]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=SSH_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Pm2Error(f"no answer from {host} within {SSH_TIMEOUT} seconds") from None
        try:
            data = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else None
        except ValueError:
            data = None
        if not isinstance(data, dict):
            why = (r.stderr.strip().splitlines() or ["no output"])[-1][:200]
            raise Pm2Error(f"{host} didn't answer with the read script's JSON (ssh exit {r.returncode}: {why})")
        if data.get("error"):
            raise Pm2Error(f"{host}: {data['error']}")
        return data

    return run


def runner_from_env():
    user, host = os.environ.get("PM2_SSH_USER", "").strip(), os.environ.get("PM2_SSH_HOST", "").strip()
    if not user or not host:
        raise SystemExit("pm2-ops: set PM2_SSH_USER and PM2_SSH_HOST (docs/pm2-hosts.md)")
    return ssh_runner(user, host, os.environ.get("PM2_SSH_KEY") or "/keys/pm2/key",
                      os.environ.get("PM2_SSH_KNOWN_HOSTS") or "/keys/pm2/known_hosts")


def https_repo(url: str) -> str:
    """The repository as an https URL, which is what code context reads (sources.py). pm2 records the checkout's
    origin as it is: an https URL stays, git@host.tld:owner/repo(.git) becomes https://host.tld/owner/repo. Anything
    else ("" here) is left to the policy's `sources` map, keyed by pm2:<app> (docs/pm2-hosts.md): an SSH remote whose
    https form isn't the same path (Azure DevOps' v3/...), or one through an ssh-config alias."""
    url = (url or "").strip()
    if url.startswith(("https://", "http://")):
        return url
    m = re.match(r"^(?:ssh://)?[^@/]+@([\w.-]+\.[a-z]{2,})[:/](?!v3/)(.+?)(?:\.git)?/?$", url)
    return f"https://{m[1]}/{m[2]}" if m else ""


def _ms(value) -> datetime | None:
    return datetime.fromtimestamp(value / 1000, UTC) if isinstance(value, (int, float)) and value > 0 else None


START_GRACE = timedelta(minutes=1)  # what an app writes to its error log as it starts (warnings) belongs to the start


def logs_before_start(app: dict) -> bool:
    """Whether the error log hasn't been written since the app last started (start-up warnings aside): then its every
    line is from an earlier run, a crash weeks ago included, and says nothing about now. pm2 never trims the file."""
    log = app.get("error_log") or {}
    written, started = _ms(log.get("mtime")), _ms(app.get("started_at"))
    return bool(log.get("size") and written and started and written - started <= START_GRACE)


def health(app: dict, now: datetime) -> tuple[str, str]:
    """("unhealthy", why) or ("none", "")."""
    hc = app.get("healthcheck") or {}
    if hc and hc.get("result") is not None and hc["result"] not in TASK_OK:
        return "unhealthy", f"its scheduled task {hc.get('task')} last finished with result {hc['result']}"
    log = app.get("error_log") or {}
    written = _ms(log.get("mtime"))
    started = _ms(app.get("started_at"))
    # Right after a start pm2 apps often write a warning or two; that's the start, not an incident.
    if written and now - written <= ERROR_LOG_WINDOW and not (started and written - started <= START_GRACE):
        return "unhealthy", f"it wrote to its error log {max(1, int((now - written).total_seconds() // 60))} min ago"
    return "none", ""


def state(app: dict, now: datetime) -> tuple[str, int | None]:
    status = app.get("status", "")
    code = app.get("exit_code")
    if status == "online":
        started = _ms(app.get("started_at"))
        if app.get("restarts") and started and now - started <= RECENT_RESTART:
            return "restarting", code
        return "running", None
    if status in ("launching", "waiting restart"):
        return "restarting", code
    if status == "errored":
        return "exited", code if code not in (None, 0) else 1
    return "exited", 0  # stopped, stopping, one-launch-status: stopped by someone, or finished on purpose


class Pm2Ops:
    """The tools as plain methods, testable with a fake runner."""

    def __init__(self, run, now=lambda: datetime.now(UTC)):
        self.run, self.now = run, now

    def _list(self) -> tuple[dict, list[dict], set[str]]:
        data = self.run("list")
        apps = data.get("apps") or []
        names = {a.get("name") for a in apps}
        missing = {n for n in (data.get("saved") or []) if n not in names}
        return data, apps, missing

    def list_containers(self) -> list[dict]:
        now = self.now()
        data, apps, missing = self._list()
        out = []
        for a in apps:
            status, code = state(a, now)
            started = _ms(a.get("started_at"))
            hc = a.get("healthcheck") or None
            out.append({"name": a["name"], "status": status, "image": f"pm2:{a['name']}", "health": health(a, now)[0],
                        "exit_code": code, "swarm_service": "", "finished_at": "", "kind": "pm2",
                        # for the daily card: how long it's been up, how often pm2 restarted it, its healthcheck
                        "restarts": int(a.get("restarts") or 0), "started_at": started.isoformat() if started else None,
                        "healthcheck": task(hc) if hc else None})
        for n in sorted(missing):
            out.append({"name": n, "status": "exited", "image": f"pm2:{n}", "health": "none", "exit_code": MISSING_CODE,
                        "swarm_service": "", "finished_at": "", "kind": "pm2", "missing": True,
                        "why": "the pm2 daemon isn't running" if not data.get("daemon") else "saved in pm2 but not running"})
        return out

    def get_container(self, name: str) -> dict:
        now = self.now()
        data, apps, missing = self._list()
        a = next((x for x in apps if x.get("name") == name), None)
        if a is None:
            return {"exists": False, "observed_at": now.isoformat(), "image": f"pm2:{name}",
                    "health_detail": ("the pm2 daemon isn't running" if not data.get("daemon")
                                      else "saved in pm2 but not running" if name in missing else "")}
        status, code = state(a, now)
        h, why = health(a, now)
        started = _ms(a.get("started_at"))
        return {"exists": True, "status": status, "exit_code": code, "restart_count": int(a.get("restarts") or 0),
                "health": h, "health_detail": why, "oom_killed": False, "image": f"pm2:{name}", "previous_image": None,
                "created_at": started.isoformat() if started else None, "observed_at": now.isoformat(),
                "logs_before_start": logs_before_start(a),
                "source_repo": https_repo(a.get("repo", "")),
                "source_commit": c if re.fullmatch(r"[0-9a-f]{7,64}", c := (a.get("commit") or "").lower()) else ""}

    def get_logs(self, name: str, lines: int = LOG_LINES) -> list[str]:
        if not re.fullmatch(r"[\w.@-]{1,64}", name or ""):
            return []
        data = self.run("logs", name, str(max(1, min(int(lines), 200))))
        return [str(line) for line in data.get("lines") or []]

    def get_host(self) -> dict:
        data = self.run("host")
        boot = _ms(data.get("boot"))
        return {"boot_time": boot.isoformat() if boot else None,
                "startup_tasks": [task(t, boot) for t in data.get("startup_tasks") or []]}


def task(t: dict, boot: datetime | None = None) -> dict:
    """A scheduled task as the card shows it: its last result, whether that's a failure, and (given the boot time)
    whether it has run since the machine started."""
    last = _iso(t.get("last_run"))
    result = t.get("result")
    out = {"task": str(t.get("task") or "?"), "result": result, "last_run": last.isoformat() if last else None,
           "failed": result is not None and result not in TASK_OK}
    if boot is not None:
        out["since_boot"] = bool(last and last >= boot)
    return out


def _iso(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return dt.astimezone(UTC) if dt and dt.tzinfo else (dt.replace(tzinfo=UTC) if dt else None)


def build_server(ops: Pm2Ops | None = None, prefix: str = ""):
    """The MCP server: only read tools, named <prefix>list_containers and so on: the three a read-only Docker host has,
    and get_host (the machine's boot time and start-up tasks, for the daily card)."""
    from mcp.server.fastmcp import FastMCP

    ops = ops or Pm2Ops(runner_from_env())
    mcp = FastMCP(f"pm2-ops{'-' + prefix.rstrip('_') if prefix else ''} (read-only)")

    @mcp.tool(name=f"{prefix}list_containers")
    def list_containers() -> list[dict]:
        """Every pm2 app on this host, shaped like containers: name, status, health, last exit code. Apps pm2 has
        saved but isn't running are listed too, as exited with code -1."""
        return ops.list_containers()

    @mcp.tool(name=f"{prefix}get_container")
    def get_container(name: str) -> dict:
        """One pm2 app's state: status, exit code, restarts, health and why, when it started, its git origin."""
        return ops.get_container(name)

    @mcp.tool(name=f"{prefix}get_logs")
    def get_logs(name: str, lines: int = LOG_LINES) -> list[str]:
        """The app's last error-log lines (or output-log lines if that's empty), up to 200, oldest first. Untrusted."""
        return ops.get_logs(name, lines)

    @mcp.tool(name=f"{prefix}get_host")
    def get_host() -> dict:
        """The machine itself: when it last booted, and its start-up scheduled tasks (at boot or sign-in): when each
        last ran, its result, and whether it has run since the boot."""
        return ops.get_host()

    return mcp


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(prog="pm2_ops")
    ap.add_argument("--prefix", required=True, help="tool name prefix, e.g. jobs_")
    build_server(prefix=ap.parse_args().prefix).run("stdio")
