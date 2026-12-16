# Porting plan: another host, and Microsoft Teams instead of Telegram

Today the agent is wired to one lab: raph runs the stack, leo is watched read-only, approvals come through a Telegram bot.
This plan makes the stack something you can point at **any Docker host** and answer from **Teams**, without loosening
any of the guarantees in [SECURITY.md](SECURITY.md). The new machine is called *the target* here. Real host names,
tenant ids and addresses stay out of this repo (it's public). They go in `.env` on the box that runs the stack.

## What's tied to the lab today

| Where | What | Change |
|---|---|---|
| `docker-compose.yml` | `leo-tunnel`, `watcher-leo`, `LEO_SSH_*`, `keys/leo` | One generic remote-host slot, named in `.env` |
| `deploy/cordon.config.js` | a hard-coded `leo` server and `leo_*` tool names | Build the read-only server from `OPSAGENT_REMOTE_HOST` |
| `src/opsagent/rules.py` | protected patterns (`*adguard*`, the lab's databases) | Policy from a file each site mounts (`config/policy.json`); today's list stays the default |
| `src/opsagent/notify/telegram.py`, `runs.py` (`telegram()`, `tell`, `notify`) | Telegram called directly from the run logic | A `Notifier` interface; Telegram and Teams behind it |
| `src/opsagent/notify/requests.py` | `chat_id`/`message_id` are `bigint` (Telegram ids) | Text columns plus a `channel` column (Teams ids are strings) |
| `src/opsagent/tracing.py` | redacts Telegram tokens | Also redact Teams webhook URLs and bot secrets |
| `rollback_container` | needs the `opsagent.previous-image` label the lab's deploy script sets | Confirm how the target deploys before enabling writes there |

## Decisions to make first

1. **Sign-off.** If the target is a work production machine, get its owner's and security's approval for a read-only
   watcher before anything is installed. It's a socket proxy and a restricted SSH key on their box, and incident text
   in a Teams chat.
2. **Where the stack runs.** Recommended: on a separate box (like raph), watching the target read-only through the
   same proxy + restricted tunnel as leo. The target only gets a socket proxy. Running the stack *on* the target
   also works, but then the gateway must use a local socket proxy instead of the raw socket.
3. **Which model writes explanations.** No home GPU box at work. Use whatever model the company allows for
   operational data. Cloud models already get redacted evidence only, never raw logs. LangSmith stays off for live
   runs, as now.
4. **Read-only, or eventually acting on the target.** Read-only needs only Teams *notifications* (phase 2). Approve
   buttons in Teams (phase 4) matter only if the agent will ever restart or roll back containers there.

## Teams: how approvals can work

Telegram was easy because the bot *pulls* updates (long-polling), so nothing inbound is ever exposed. Teams has no
equivalent, so the design splits in two:

- **Notifications (outbound only): a Teams Workflows webhook.** The agent POSTs an Adaptive Card to a "post to a
  channel/chat when a webhook request is received" workflow. No app registration and no inbound port. The webhook URL
  is a secret. Use Workflows, not the old Office 365 Connector incoming webhooks, which Microsoft is retiring.
- **Approve/Reject buttons: a Teams bot (Azure Bot + Entra app registration).** A card with `Action.Execute`
  buttons. Teams sends the tap, with the user's Entra object id, to the bot's messaging endpoint. That id plays the
  role of `TELEGRAM_ALLOWED_USERS`. The catch: Microsoft must reach that endpoint over public HTTPS. So the bot runs
  as its own small service with its own ingress (the company's reverse proxy, or a relay IT approves). It validates
  the Bot Framework token on every request and can only call `runs.answer`, through the same first-answer claim as
  the CLI and API. The API itself stays on localhost.

Rejected: **Power Automate "post a card and wait for a response"** also needs a way back in (an HTTP call to the
agent, or an on-premises data gateway), and needs a Premium licence. **Graph API polling** can't post chat messages as
an app (application permissions don't allow it), so it would need a user's delegated login.

## Phases

### Phase 1: no lab names in code (done Dec 4)

- [x] `Notifier` protocol in `notify/` (`report(text)`, `ask(request, store) -> bool`); `runs.notify` and `tell` go
  through it. `OPSAGENT_NOTIFY=telegram|none` picks the channel (`teams` joined in phase 2). Unset means telegram if
  it's set up, as before. A misspelled value is an error, never silence. The summary's `telegram` key is now
  `notified`.
- [x] Approval-request table: `channel text`, and `chat_id`/`message_id` changed from `bigint` to `text`, migrated in
  place on first start (tested on a copy of the old table).
- [x] Remote host from config: `OPSAGENT_REMOTE_HOST` (a short name, e.g. `leo`), `REMOTE_SSH_USER`,
  `REMOTE_SSH_HOST`, the key at `keys/remote`. The compose services are `remote-tunnel` and `watcher-remote`
  (profile `remote`; the watcher runs `watch --remote`). The Cordon config adds the read-only server under that name,
  with `<name>_*` tools, and none without it.
- [x] Policy file: `config/policy.json` (JSON, so no new dependency; `config/policy.example.json` is the template,
  and the real one is gitignored). Set `OPSAGENT_POLICY=/app/config/policy.json`. It's mounted into the gateway,
  whose docker-ops servers read it too. A file that's set but missing or invalid stops the process. `opsagent-*` is
  always protected.
- [x] `opsagent doctor` checks the policy, Postgres, the gateway and its token, the remote host (it answers, and the
  gateway offers *no* write tools for it), the chat channel (Telegram `getMe`; nothing is sent) and the API token.
  It only reads and never prints secrets. `docker compose run --rm agent doctor`.
- [x] raph and leo run on the new names (`OPSAGENT_REMOTE_HOST=leo`). The tests pass, and the read-only watcher
  test runs as both `leo` and `prod3`.

**Moving an existing box to these names** (done on raph): back up the directory; in `.env` rename `LEO_SSH_USER` and
`LEO_SSH_HOST` to `REMOTE_SSH_USER` and `REMOTE_SSH_HOST`, set `COMPOSE_PROFILES=remote`, and add
`OPSAGENT_REMOTE_HOST=leo`; copy `keys/leo` and `keys/leo_known_hosts` to `keys/remote` and `keys/remote_known_hosts`;
then `docker compose build gateway && docker compose up -d --remove-orphans`, and run `doctor`. Thread ids don't
change (`triage/leo/...`), so earlier runs are still found.

### Phase 2: Teams notifications (code done Dec 4; waiting on a test channel)

- [x] `notify/teams.py`: `TeamsWebhook` posts an Adaptive Card for each message the agent sends (read-only report,
  escalation, stopped run). An approval request becomes a card that says how to answer (the API or
  `opsagent approve`), because a webhook has no buttons that call back. Text from containers and the model goes in
  `TextRun`s, which Teams shows as typed, so a log line can't become a link.
- [x] `OPSAGENT_NOTIFY=teams` and `TEAMS_WEBHOOK_URL` (secret) in `.env.example` and the compose file. The URL must be
  https on `*.logic.azure.com` or `*.powerplatform.com`, so incident text can't go to a mistyped host. Teams chosen
  without a usable URL is an error. The URL never appears in errors, logs or `repr`, and `tracing.py` redacts
  workflow URLs and `sig=` values.
- [x] `doctor` checks the URL without calling it. `opsagent notify-test` posts one test card, for any channel.
- [x] Tests with a fake HTTP client (`tests/test_teams.py`). 260 pass on raph.
- [ ] A real card in a test channel, on the work deployment (needs a webhook URL; see below). The lab (raph) stays
  on Telegram and never gets Teams settings.

**Setting up the webhook.** In Teams, open the channel (or chat) and choose *Workflows*, then the template **"Post
to a channel when a webhook request is received"** (or *"...to a chat..."*). Pick the team and channel and copy the
URL it shows. On the box: `TEAMS_WEBHOOK_URL=<url>` and `OPSAGENT_NOTIFY=teams` in `.env`, then
`docker compose up -d`, `docker compose run --rm agent doctor` and `docker compose run --rm agent notify-test`.
For a request card: `docker compose run --rm agent triage --fixture tests/fixtures/deploy_missing_module.json
--no-model`, then reject it with `opsagent approve`. The Telegram bot service idles while the channel is teams.

Done when a fixture run on the work deployment with `OPSAGENT_NOTIFY=teams` puts a readable card in a test channel.

### Phase 3: the target, read-only (about 1 day, plus the sign-off)

- [x] On the target: docker-socket-proxy pinned by digest, localhost only, `POST=0` (the same as leo). Scripted in
  `scripts/prepare-target.sh` (no sudo; `proxy`, `check`, `undo`). Running on the work target since Dec 7; `check`
  shows reads pass and restart, stop, kill, create, pull and delete get 403.
- [x] A dedicated SSH key restricted in `authorized_keys` to forwarding that one port, with no shell, limited to the
  runner's address: `prepare-target.sh key 'ssh-ed25519 ...' <runner-ip>`. In place since Dec 14: a shell and a
  forward to any other port are refused.
- [x] On the runner: `.env` with `OPSAGENT_REMOTE_HOST`, `REMOTE_SSH_*`, `COMPOSE_PROFILES=remote`, and the
  target's protected list in `config/policy.json` (its databases, anything holding customer data). On a shared host,
  `watch_images` (e.g. `["yourorg/*"]`) limits the watcher to one team's images; others are never triaged or reported.
  Before Docker's first start on the runner, `/etc/docker/daemon.json` sets `bip` and `default-address-pools` to
  ranges the office and VPN don't use, so Docker's bridges never shadow a route.
- [x] `opsagent doctor`, then `docker compose up -d`. Prove a write is refused three ways, as SECURITY.md does for leo.
  Done Dec 14: the proxy answers changes with 403, the key forwards only that port, and the gateway's server for the
  host has only the three read tools (restart, rollback and exec are unknown tools).
- [ ] Run for two weeks. Every report is reviewed, and false alarms become fixtures (with identifying parts removed,
  kept off the public repo if they come from work).

Done when the target's incidents reach Teams and nothing can change the target.

### Phase 4: Approve/Reject in Teams (about 3 days, plus IT time; only if writes are wanted)

- [ ] Entra app registration, Azure Bot resource and Azure Relay (tenant admin). Teams app manifest installed for
  the approvers. The checklist is [teams-bot.md](teams-bot.md).
- [x] `opsagent teamsbot` (OPSAGENT_NOTIFY=teamsbot, profile `teamsbot`): validates the Bot Framework JWT, accepts
  `Action.Execute` taps only from `TEAMS_BOT_APPROVERS` (Entra object ids), claims the answer, resumes the run, and
  replaces the card with the outcome. The ingress is an Azure Relay hybrid connection the box connects out to.
- [x] The same tests `test_telegram.py` has: a stranger's tap is refused, a double tap resumes once, an answer
  already given elsewhere shows "already answered", an unknown request is rejected (`tests/test_teamsbot.py`,
  `tests/test_relay.py`).

### Phase 5: writes on the target (later, separate sign-off)

- [ ] Decide how rollback works there. The lab's rollback needs an `opsagent.previous-image` label from its deploy
  script. Either the target's deploys set it, or rollback stays off and only restart is allowed.
- [ ] A write-capable server for the target in the Cordon config (still rate-limited, with the call-graph rule and
  the protected list), reached through a proxy that allows only restart (and rollback, if enabled).

## What doesn't change

The graph, the rules, checkpointing, the one-answer-per-run claim, the gateway in front of every call, the protected
list, and the rule that live runs are never traced to the cloud. Telegram stays a supported channel.
