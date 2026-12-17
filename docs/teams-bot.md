# Teams approvals with buttons: the bot

The webhook channel (`OPSAGENT_NOTIFY=teams`) posts cards but can't take a tap. The bot (`OPSAGENT_NOTIFY=teamsbot`)
posts the same cards with **Approve** and **Reject** on approval requests. A tap from someone on the approver list
answers the run, under the same first-answer claim as the API, the CLI and Telegram, and the card is redrawn with who
answered and what happened.

```
Teams ──tap──▶ Azure Bot Service ──POST──▶ Azure Relay (hybrid connection, public address)
                                                   │  the box holds this connection open, outbound
                                                   ▼
                                     teamsbot service on the box ──▶ the run (same claim as API/CLI)
```

Nothing on the box listens: the `teamsbot` service connects out to the relay and receives requests over that
connection. The agent's API and the gateway stay on localhost. What's checked on every request is in
[SECURITY.md](SECURITY.md) (the Teams bot section).

It's off until every step below is done. The webhook stays the default and the fallback.

## What IT creates

All in the organisation's own tenant and subscription. Names in `<...>` are suggestions.

1. **App registration** (Entra ID → App registrations → New registration)
   - Name `<ops-agent-bot>`, **Accounts in this organizational directory only** (single tenant). No redirect URI.
   - Certificates & secrets → New client secret (e.g. 6 or 12 months). The value goes to the agent's `.env` as
     `TEAMS_BOT_APP_SECRET`, by a secure channel, never in a ticket.
   - Note the **Application (client) ID** (`TEAMS_BOT_APP_ID`) and the **Directory (tenant) ID** (`TEAMS_BOT_TENANT_ID`).
   - No API permissions are needed.

2. **Azure Relay** (a resource group in the subscription → Create → Relay)
   - Namespace `<opsagent-relay>` (Standard tier; about $10 a month for one listener).
   - Hybrid Connections → **+ Hybrid Connection**, name `<opsbot>`, **Requires Client Authorization: off**. Bot Service
     can't sign a relay token, so senders aren't asked for one; the bot checks Microsoft's token on every request instead.
     This must be off: with it on, the relay takes the request's `Authorization` header as its own credential and strips
     it, so Microsoft's token would never reach the bot and every message would be refused.
   - On that hybrid connection: Shared access policies → **+ Add**, name `<listen>`, **Listen only**. Its name and
     primary key are `AZURE_RELAY_KEY_NAME` and `AZURE_RELAY_KEY` (the key is a secret: `.env` only).
   - Namespace name → `AZURE_RELAY_NAMESPACE`, hybrid connection name → `AZURE_RELAY_PATH`.

3. **Azure Bot** (Create → Azure Bot)
   - Bot handle `<ops-agent-bot>`, pricing tier Standard or Free, **Type of App: Single Tenant**, **Use existing app
     registration** with the app id and tenant id from step 1.
   - Configuration → **Messaging endpoint**:
     `https://<opsagent-relay>.servicebus.windows.net/<opsbot>/api/messages`
   - Channels → **Microsoft Teams** → accept the terms → Apply.

4. **Teams app** (from [teams-bot/](teams-bot/))
   - In `manifest.json`, replace `{{TEAMS_BOT_APP_ID}}` (both places) with the app id, and the `{{ORGANISATION...}}`
     placeholders. `color.png` and `outline.png` are simple placeholder icons; swap them if you like. The manifest
     is version 1.25 with `"supportsChannelFeatures": "tier1"`: the Teams admin center now refuses custom apps that
     don't opt in to shared and private channel support. Raise `version` for each new upload of the same app.
   - Zip the three files (at the top of the zip, no folder) and upload it in the **Teams admin center** → Teams apps →
     Manage apps → Upload new app. Allow it for the people who answer approvals.
   - Add the app to the team, and pick the channel where requests should go. Installing it is what tells the bot
     where to post.

5. **Approvers**: the Entra **Object ID** of each person who may answer (Entra ID → Users → the person → Object ID).
   They go in `TEAMS_BOT_APPROVERS`, comma separated. Anyone else's tap is refused.

## Switching it on (on the agent box)

```bash
# .env: the values from above (secrets never in a ticket or chat)
OPSAGENT_NOTIFY=teamsbot
TEAMS_BOT_APP_ID=...        TEAMS_BOT_APP_SECRET=...     TEAMS_BOT_TENANT_ID=...
TEAMS_BOT_APPROVERS=<object id>,<object id>
AZURE_RELAY_NAMESPACE=...   AZURE_RELAY_PATH=...
AZURE_RELAY_KEY_NAME=...    AZURE_RELAY_KEY=...
COMPOSE_PROFILES=remote,teamsbot      # add teamsbot to whatever is there

docker compose up -d                  # starts the teamsbot service; restarts the others with the new channel
docker compose logs teamsbot          # "relay: listening on ..."
```

Then add the app to the channel in Teams (step 4). Until it's installed the bot doesn't know where to post, and
`doctor` says so.

```bash
docker compose run --rm agent doctor        # the "teams bot" line: app token, approvers, relay up, conversation
docker compose run --rm agent notify-test   # one test card from the bot
```

A test approval: `docker compose run --rm agent triage --fixture tests/fixtures/<a rollback fixture>.json --no-model`
posts a request marked "Test"; tapping Approve answers it, and a replayed sample never changes a container.

## Settings

| Setting | What |
|---|---|
| `OPSAGENT_NOTIFY=teamsbot` | Use the bot instead of the webhook |
| `TEAMS_BOT_APP_ID`, `TEAMS_BOT_TENANT_ID` | From the app registration |
| `TEAMS_BOT_APP_SECRET` | Its client secret. `.env` only |
| `TEAMS_BOT_APPROVERS` | Entra object ids of the people who may answer; empty refuses every tap |
| `TEAMS_BOT_MAX_AGE_HOURS` | Requests older than this can't be answered from Teams (default 24); `opsagent approve` still can |
| `AZURE_RELAY_NAMESPACE`, `AZURE_RELAY_PATH` | The relay namespace (name or full host) and hybrid connection |
| `AZURE_RELAY_KEY_NAME`, `AZURE_RELAY_KEY` | The Listen-only rule. The key: `.env` only |

## Going back

Set `OPSAGENT_NOTIFY=teams` (the webhook), take `teamsbot` out of `COMPOSE_PROFILES`, `docker compose up -d` and
`docker compose stop teamsbot`. To remove it entirely: delete the Azure Bot, the relay namespace, the app registration
and the Teams app.
