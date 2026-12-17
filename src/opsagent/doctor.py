"""`opsagent doctor`: is this box set up? The first command on a new box, and the last before `docker compose up -d`.

Every check only reads: nothing is restarted, no chat message is sent. Secrets are never printed, only whether they're
set. Exits 1 if anything failed; a check that doesn't apply here (no remote host, no chat channel) is skipped.
"""

from __future__ import annotations

import os
from typing import Callable

OK, FAIL, SKIP = "ok", "FAIL", "skip"
REMOTE_WRITE_TOOLS = ("restart_container", "rollback_container", "exec_in_container")


def check_policy() -> tuple[str, str]:
    from .rules import DEFAULT_POLICY  # a bad policy file already stopped the process on import

    where = os.environ.get("OPSAGENT_POLICY") or "built-in default"
    return OK, f"{where}: {len(DEFAULT_POLICY.protected)} protected patterns"


def check_database() -> tuple[str, str]:
    from .checkpoint import dsn

    if not dsn():
        return FAIL, "OPSAGENT_DB isn't set: no checkpoints, no approvals"
    try:
        import psycopg

        with psycopg.connect(dsn(), connect_timeout=5) as c:
            c.execute("SELECT 1")
    except Exception as e:
        return FAIL, f"can't connect ({type(e).__name__})"  # the message could carry the DSN, password and all
    return OK, "Postgres answers"


def check_gateway(gw) -> tuple[str, str]:
    if gw is None:
        return FAIL, "CORDON_URL isn't set: the agent reaches containers only through the gateway"
    if not gw.token:
        return FAIL, "CORDON_GATEWAY_TOKEN isn't set"
    try:
        tools = set(gw.list_tools())
    except Exception as e:
        return FAIL, f"can't list tools ({type(e).__name__}): is the gateway up, and is the token right?"
    if "list_containers" not in tools:
        return FAIL, "the gateway doesn't offer list_containers (deploy/cordon.config.js)"
    try:
        n = len(gw.call("list_containers", {}))
    except Exception as e:
        return FAIL, f"list_containers failed: {e}"
    return OK, f"{len(tools)} tools; the local engine has {n} containers"


def check_remote(gw) -> tuple[str, str]:
    from .tools.gateway import remote_host

    return _check_host(gw, "OPSAGENT_REMOTE_HOST", remote_host, "containers", "is the tunnel up? docker compose logs remote-tunnel")


def check_pm2(gw) -> tuple[str, str]:
    from .tools.gateway import pm2_host

    return _check_host(gw, "OPSAGENT_PM2_HOST", pm2_host, "pm2 apps",
                       "is the read script installed and the key pinned to it? docs/pm2-hosts.md; docker compose logs gateway")


def _check_host(gw, var: str, validate, things: str, hint: str) -> tuple[str, str]:
    name = os.environ.get(var, "").strip()
    if not name:
        return SKIP, f"no read-only host ({var})"
    try:
        validate()
    except SystemExit as e:
        return FAIL, str(e)
    if gw is None:
        return FAIL, "needs the gateway (CORDON_URL)"
    try:
        tools = set(gw.list_tools())
    except Exception as e:
        return FAIL, f"can't list tools ({type(e).__name__})"
    writes = sorted(f"{name}_{t}" for t in REMOTE_WRITE_TOOLS if f"{name}_{t}" in tools)
    if writes:
        return FAIL, f"{name} must be read-only, but the gateway offers {', '.join(writes)}"
    if f"{name}_list_containers" not in tools:
        return FAIL, f"the gateway has no {name}_* tools: is {var} set for the gateway too?"
    try:
        n = len(gw.call(f"{name}_list_containers", {}))
    except Exception as e:
        return FAIL, f"{name}_list_containers failed: {e} ({hint})"
    return OK, f"{name}: {n} {things}, read-only (no write tools)"


def check_channel() -> tuple[str, str]:
    from .notify import channel

    try:
        ch = channel()
    except ValueError as e:
        return FAIL, str(e)
    if ch == "none":
        return SKIP, "no chat channel: approvals go through the API or `opsagent approve`"
    if ch == "teams":
        from .notify.teams import TeamsWebhook, webhook_host

        try:
            teams = TeamsWebhook.from_env()
        except ValueError as e:
            return FAIL, str(e)
        if teams is None:
            return FAIL, "OPSAGENT_NOTIFY=teams but TEAMS_WEBHOOK_URL isn't set"
        # A webhook can't be checked without posting to the channel: notify-test does that, on purpose.
        return OK, (f"teams: webhook on {webhook_host(teams.url)} (not called; `opsagent notify-test` posts a card). "
                    "Approvals: the API or `opsagent approve`")
    if ch == "teamsbot":
        return OK, "teamsbot: cards with Approve and Reject buttons from the Teams bot (the teams bot line checks it)"
    from .notify.telegram import Telegram

    tg = Telegram.from_env()
    if tg is None:
        return FAIL, "OPSAGENT_NOTIFY=telegram but TELEGRAM_BOT_TOKEN isn't set"
    if not tg.ready:
        return FAIL, "Telegram is in setup mode: set TELEGRAM_CHAT_ID (and TELEGRAM_ALLOWED_USERS)"
    try:
        me = tg.call("getMe")
    except Exception as e:
        return FAIL, f"the Bot API refused or didn't answer ({type(e).__name__})"
    return OK, f"telegram: @{me.get('username', '?')}, {len(tg.allowed)} approver(s)"


def check_teamsbot(bot=None, now=None) -> tuple[str, str]:
    """The Teams bot (only with OPSAGENT_NOTIFY=teamsbot): its settings (never their values), an app token from Entra,
    the approvers, the relay's last heartbeat and the conversation it was installed in. Nothing is posted."""
    from datetime import UTC, datetime

    from .notify import channel, relay
    from .notify.teamsbot import TeamsBot, approvers_from_env

    try:
        if channel() != "teamsbot":
            return SKIP, "no Teams bot (OPSAGENT_NOTIFY=teamsbot)"
    except ValueError as e:
        return FAIL, str(e)

    missing = [n for n in ("TEAMS_BOT_APP_ID", "TEAMS_BOT_APP_SECRET", "TEAMS_BOT_TENANT_ID") if not os.environ.get(n, "").strip()]
    missing += relay.missing_settings()
    if missing:
        return FAIL, f"OPSAGENT_NOTIFY=teamsbot but {', '.join(missing)} isn't set"
    try:
        bot = bot or TeamsBot.from_env()
    except ValueError as e:
        return FAIL, str(e)
    try:
        bot.connector.token()
    except Exception as e:
        return FAIL, f"couldn't get an app token from Entra ({type(e).__name__}): check TEAMS_BOT_APP_ID/SECRET/TENANT_ID"
    approvers = approvers_from_env()
    problems = [] if approvers else ["no approvers (TEAMS_BOT_APPROVERS): taps are all refused"]
    beat = bot.state.get("relay")
    age = ((now or datetime.now(UTC)) - beat["updated_at"]).total_seconds() if beat else None
    if age is None or age > 180:
        problems.append("the relay listener isn't checking in (is the teamsbot service up? docker compose logs teamsbot)")
    conv = bot.state.get("conversation")
    if not conv:
        problems.append("not installed in a team yet: add the app to the channel")
    detail = (f"teamsbot: app token ok, {len(approvers)} approver(s), relay "
              f"{'up' if age is not None and age <= 180 else 'down'}, "
              f"{'posting to ' + (conv.get('team') or 'its conversation') if conv else 'no conversation'}")
    return (FAIL, f"{detail}; {'; '.join(problems)}") if problems else (OK, detail)


def check_api_token() -> tuple[str, str]:
    token = os.environ.get("OPSAGENT_API_TOKEN", "")
    if not token:
        return SKIP, "OPSAGENT_API_TOKEN isn't set: the API won't start"
    return (OK, "set") if len(token) >= 24 else (FAIL, "shorter than 24 characters: the API refuses it")


def check_hermes() -> tuple[str, str]:
    """The optional "Ask Hermes" button. Checked without calling Hermes: a call would start an agent run."""
    from .notify.hermes import HermesHandoff

    if not (os.environ.get("HERMES_WEBHOOK_URL", "").strip() or os.environ.get("HERMES_WEBHOOK_SECRET")):
        return SKIP, "no Hermes handoff (HERMES_WEBHOOK_URL, HERMES_WEBHOOK_SECRET)"
    try:
        handoff = HermesHandoff.from_env()
    except ValueError as e:
        return FAIL, f"{e}: Telegram reports go out without the 'Ask Hermes' button"
    if handoff is None:
        return FAIL, "set both HERMES_WEBHOOK_URL and HERMES_WEBHOOK_SECRET, or neither"
    return OK, "Telegram reports get an 'Ask Hermes' button (Hermes not called)"


def check_cloud_logs() -> tuple[str, str]:
    from .explain import cloud_logs

    try:
        mode = cloud_logs()
    except ValueError as e:
        return FAIL, str(e)
    if mode == "redacted":
        return OK, "redacted: cloud models get the log lines, with secrets and personal data masked"
    return OK, "withheld: cloud models never see log lines, only the evidence"


def check_sources() -> tuple[str, str]:
    """Code context (sources.py). Checked without calling the git host: `opsagent code-check` does that."""
    import shutil

    from .rules import DEFAULT_POLICY
    from .sources import Sources

    src = Sources.from_env()
    if src is None:
        return SKIP, "no code context (SOURCE_GIT_HOSTS)"
    if shutil.which("git") is None:
        return FAIL, "git isn't installed in this image: rebuild it (docker compose build)"
    if not src.has_token:
        return FAIL, (f"SOURCE_GIT_TOKEN isn't set: private repositories on {', '.join(src.hosts)} can't be read "
                      "(a read-only token, .env only; or empty SOURCE_GIT_HOSTS to turn code context off)")
    cached = len(list(src.root.glob("*/*.git"))) if src.root.is_dir() else 0
    return OK, (f"{', '.join(src.hosts)}, token set; {len(DEFAULT_POLICY.sources)} image pattern(s) in the policy's sources; "
                f"{cached} repositories mirrored in {src.root}/ (`opsagent code-check --container NAME` tries one)")


def check_patches() -> tuple[str, str]:
    """Proposed fixes (patches.py): shown in alerts, never applied."""
    from .patches import MAX_FILES, MAX_LINES, enabled
    from .sources import Sources

    if not enabled():
        return SKIP, "no proposed patches (OPSAGENT_PROPOSE_PATCHES)"
    if Sources.from_env() is None:
        return FAIL, "OPSAGENT_PROPOSE_PATCHES is on but code context is off (SOURCE_GIT_HOSTS): no patch can be proposed"
    return OK, (f"proposed in alerts as a diff, at most {MAX_FILES} files / {MAX_LINES} lines, checked with git apply "
                "--check; never applied, nothing is written")


def check_pull_requests() -> tuple[str, str]:
    """Draft pull requests (pullrequests.py). The write token only reaches the pullrequest service, so from any other
    service it's expected to be missing: this says where it's looked for, and never calls the repository."""
    from .patches import enabled as patches_on
    from .pullrequests import enabled

    if not enabled():
        return SKIP, "no draft pull requests (OPSAGENT_OPEN_PRS)"
    if not patches_on():
        return FAIL, "OPSAGENT_OPEN_PRS is on but OPSAGENT_PROPOSE_PATCHES is off: there's no patch to open"
    has = bool(os.environ.get("SOURCE_GIT_WRITE_TOKEN"))
    return OK, ("on: `docker compose run --rm pullrequest open-pr --thread ... --by NAME` opens a draft, never merges; "
                f"write token {'set here' if has else 'not in this service (only the pullrequest service gets it)'}")


def doctor(gw_factory: Callable | None = None, log=print) -> int:
    from . import runs

    gw = (gw_factory or runs.gateway)()
    checks = [("policy", check_policy), ("database", check_database), ("gateway", lambda: check_gateway(gw)),
              ("remote host", lambda: check_remote(gw)), ("pm2 host", lambda: check_pm2(gw)), ("chat channel", check_channel), ("teams bot", check_teamsbot), ("hermes", check_hermes),
              ("api token", check_api_token), ("cloud logs", check_cloud_logs), ("source code", check_sources), ("patches", check_patches),
              ("pull requests", check_pull_requests)]
    failed = 0
    for name, fn in checks:
        try:
            status, detail = fn()
        except Exception as e:  # one broken check mustn't hide the others
            status, detail = FAIL, f"{type(e).__name__}: {e}"
        failed += status == FAIL
        log(f"{status:<4}  {name:<12}  {detail}")
    log("all good" if not failed else f"{failed} check(s) failed")
    return 1 if failed else 0
