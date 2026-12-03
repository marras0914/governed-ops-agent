#!/bin/bash
# The two-minute demo, on the staging box with the stack up (docker compose up -d): a deploy breaks an app, a run
# streams its steps and pauses for approval, the agent is restarted while it waits, and the approval resumes it.
# Record the terminal while it runs. PAUSE=seconds between steps (default 3). The approval request also goes to
# Telegram: leave it for step 5, or tap it to show that the first answer wins (step 5 then gets a 409).
set -e
cd "$(dirname "$0")/.."
TOKEN=$(grep '^OPSAGENT_API_TOKEN=' .env | cut -d= -f2-)
THREAD_FILE=$(mktemp)
api() { curl -s -N "http://127.0.0.1:8077$1" -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' "${@:2}"; }
say() { printf '\n\033[1m# %s\033[0m\n' "$*"; sleep "${PAUSE:-3}"; }

docker compose stop watcher >/dev/null 2>&1  # this demo starts the run by hand; the watcher would also find it

say "1. A deploy breaks the app"
docker compose run --rm demo broken
sleep 8
docker ps --filter name=demo-app --format '   {{.Names}}: {{.Image}}, {{.Status}}'

say "2. Triage it through the API: each step streams in, then the run pauses for a person"
api /runs -X POST -d '{"container":"demo-app"}' | python3 scripts/show-events.py "$THREAD_FILE"
THREAD=$(cat "$THREAD_FILE")

say "3. Restart the agent while the run waits (API and bot; the state is in Postgres)"
docker compose restart api bot 2>&1 | grep -i started
until curl -s -o /dev/null http://127.0.0.1:8077/health; do sleep 1; done

say "4. The run is still there, waiting"
api "/runs/$THREAD" | python3 -c 'import json,sys; r=json.load(sys.stdin); print("  ", r["thread"] + ":", r["status"] + ", path", " > ".join(r["path"]))'

say "5. Approve it (Telegram works the same way; the first answer wins)"
OUT=$(mktemp)
code=$(api "/runs/$THREAD/approval" -X POST -d '{"decision":"approve","by":"demo"}' -o "$OUT" -w '%{http_code}')
if [ "$code" = 200 ]; then python3 scripts/show-events.py < "$OUT"
else echo "   $code: $(python3 -c 'import json,sys; print(json.load(sys.stdin)["detail"])' < "$OUT") (someone answered first, e.g. in Telegram)"
fi
rm -f "$OUT"

say "6. The app is back on its previous image"
docker ps --filter name=demo-app --format '   {{.Names}}: {{.Image}}, {{.Status}}'
printf '   '; curl -s http://127.0.0.1:8099/

docker compose start watcher >/dev/null 2>&1
rm -f "$THREAD_FILE"
