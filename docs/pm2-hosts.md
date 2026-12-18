# Watching a pm2 host

Some apps don't run in Docker: they run under [pm2](https://pm2.keymetrics.io/) on a Windows or Linux box. The agent
can watch one such host, read-only, next to (or instead of) a Docker host. Its apps show up like containers on a
read-only host: a crashed, vanished or failing app is diagnosed and reported to the chat channel, with code context if
the app is a git checkout, and nothing on the host is ever changed.

## How it works

```
watcher-pm2 ──> gateway (Cordon) ──> pm2-ops (read tools only) ──ssh──> pm2 host
                                                                        └─ authorized_keys pins the key to
                                                                           opsagent-pm2-read.js: "list", "host", "logs NAME N"
```

- **`deploy/pm2/opsagent-pm2-read.js`** runs on the host. It is the only thing the agent's key may run there: the key
  is pinned to it with `command="..."` in `authorized_keys`, so the agent can't get a shell, forward ports or run pm2
  itself. It answers three requests and refuses everything else:
  - `list`: every pm2 app (status, restarts, exit code, start time, the git origin and commit pm2 recorded, when the
    error log was last written) plus the apps saved with `pm2 save`, and on Windows the last result of a scheduled
    task named `<app>-healthcheck`;
  - `host`: when the machine last booted, and on Windows the account's own start-up scheduled tasks (a boot or
    sign-in trigger, run as the account pm2 runs as, filed in a task folder of their own such as `\apps\`: not the
    root folder, where updaters put theirs, nor `\Microsoft\`; at most 10): when each last ran and its result. It
    doesn't call pm2;
  - `logs NAME N`: the app's last N (at most 200) error-log lines, or output-log lines if the error log is empty.

  It never sends environment variables: pm2 keeps each app's environment, secrets and all, in its process list, so the
  script copies out named fields only. If the pm2 daemon isn't running it says so without calling pm2, because any pm2
  command would start a new, empty daemon.
- **`opsagent.mcp_server.pm2_ops`** runs inside the gateway. It has the three read tools a read-only Docker host has
  (`<host>_list_containers`, `<host>_get_container`, `<host>_get_logs`), plus `<host>_get_host` (the `host` request),
  and no write tools.
- **`watcher-pm2`** (compose profile `pm2`) runs `opsagent watch --pm2` every minute. `opsagent doctor` gets a
  `pm2 host` line, and the daily card gets the host's summary with one line per app (uptime, restarts, its
  healthcheck's last result) and a `<host> box` line: how long since the machine booted and whether its start-up tasks
  ran after that boot. A start-up task that failed, or that ran before but not since the boot, makes it need a look; one
  that has never run doesn't.

The `host` request is new since the first version of the script: after updating the agent, copy the script to the
host again (same path), or the box line says it couldn't check.

## What counts as trouble

| pm2 says | the agent sees | an incident? |
|---|---|---|
| `online` | running | no, unless unhealthy (below) |
| `online`, restarted in the last 5 minutes | restarting | yes |
| `launching`, `waiting restart` | restarting | yes |
| `errored` | exited with its code | yes: it crashed and pm2 gave up |
| `stopped` | exited, code 0 | no: someone stopped it |
| saved (`pm2 save`) but not in the list | not running | yes: the app is just gone |
| the daemon isn't running | every saved app not running | yes |

An app is **unhealthy** when its `<app>-healthcheck` scheduled task last failed (any result but success, running,
never run or queued), or when it wrote to its error log in the last 15 minutes (not counting the minute after it
started). Like any incident on a read-only host, one problem is one report: per app, per start, or per day for an app
that has been up longer than a day.

`Policy.watch_images` doesn't apply: it picks Docker images, and every pm2 app on the host is watched.

## Code context

When an app's folder is a git checkout, pm2 records its origin and commit, and the alert can point at the code its
stack trace names (`SOURCE_GIT_HOSTS`, as for containers). An https origin, or `git@host:owner/repo`, is used as it
is. Any other origin (one through an ssh-config alias, or Azure DevOps' `v3/...` SSH form) needs the repository's
https URL in the policy's `sources` map, keyed by `pm2:<app>`; the commit still comes from pm2:

```json
"sources": { "pm2:billing": "https://git.example.com/acme/billing" }
```

## Setup

On the **pm2 host**, as an administrator:

1. Copy `deploy/pm2/opsagent-pm2-read.js` somewhere only administrators can change, e.g.
   `C:\ProgramData\opsagent\opsagent-pm2-read.js` (Linux: `/opt/opsagent/opsagent-pm2-read.js`, owned by root).
2. Check it as the account that runs pm2: `set SSH_ORIGINAL_COMMAND=list` then
   `node C:\ProgramData\opsagent\opsagent-pm2-read.js` prints one line of JSON with every app.

On the **agent box**:

3. Make the key: `mkdir -p keys/pm2 && ssh-keygen -t ed25519 -N '' -C opsagent-pm2 -f keys/pm2/key`.
4. Record the host's own key: `ssh-keyscan -t ed25519 HOST > keys/pm2/known_hosts` (check its fingerprint against the
   host's `ssh-keygen -lf C:\ProgramData\ssh\ssh_host_ed25519_key.pub`).

Back on the **pm2 host**, add the public key (`keys/pm2/key.pub`) with the pin, on one line, to the account that
runs pm2. On Windows that's `C:\ProgramData\ssh\administrators_authorized_keys` if the account is a local
administrator (Windows' sshd ignores the account's own file then), else `C:\Users\ACCOUNT\.ssh\authorized_keys`:

```
command="node C:\ProgramData\opsagent\opsagent-pm2-read.js",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA... opsagent-pm2
```

`administrators_authorized_keys` must be writable only by Administrators and SYSTEM
(`icacls ... /inheritance:r /grant Administrators:F /grant SYSTEM:F`), or sshd ignores it.

Then in `.env` on the agent box:

```
OPSAGENT_PM2_HOST=jobs            # a short name: its tools' prefix and part of its runs' threads
PM2_SSH_USER=account@example.com  # the account that runs pm2
PM2_SSH_HOST=host.example.com
COMPOSE_PROFILES=...,pm2          # add pm2 to what's there
```

A Windows domain account goes as `account@domain`, not `DOMAIN\account`: Linux's ssh refuses a backslash in a user
name given on its command line, and Windows' sshd takes either form.

`docker compose build gateway && docker compose up -d`, then `docker compose run --rm agent doctor`: the `pm2 host`
line should say how many apps it sees, read-only.

To check the pin from the agent box: `ssh -n -i keys/pm2/key -l account@example.com HOST list` prints the JSON, and
`... HOST whoami` is refused. A pm2 host's reads take about 10 seconds (pm2 and a scheduled-task query run on the host
each time); the agent allows them a minute.

## Undo

Take `pm2` out of `COMPOSE_PROFILES` and empty `OPSAGENT_PM2_HOST`, then `docker compose up -d --remove-orphans`.
On the host, delete the key's line from `authorized_keys` and the script.
