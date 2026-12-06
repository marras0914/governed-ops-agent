#!/bin/bash
# What another agent (e.g. Hermes) may ask this stack over SSH, and nothing else. Install as the forced command of a
# key of its own in ~/.ssh/authorized_keys on the box running the stack:
#   command="/path/to/governed-ops-agent/scripts/ssh-gate.sh",restrict ssh-ed25519 AAAA... hermes
# The key can then only run the requests below: read runs, start a triage, check the setup. There is no way to
# approve: a restart or rollback a triage proposes still waits for a person's tap. The API token stays on this box.
#
#   recent                       the last 10 runs: thread and whether a request is waiting/answered
#   run THREAD                   one run's saved summary (JSON)
#   triage CONTAINER [HOST]      diagnose a container here, or on a read-only HOST (OPSAGENT_REMOTE_HOST)
#   doctor                       the setup check
set -euo pipefail
cd "$(dirname "$0")/.."
env_get() { local v; v=$( (grep -E "^$1=" .env || true) | tail -1 | cut -d= -f2- | tr -d "\"'\r"); echo "${v:-${2:-}}"; }
read -r cmd a1 a2 extra <<<"${SSH_ORIGINAL_COMMAND:-}"
[ -z "${extra:-}" ] || { echo "too many arguments" >&2; exit 2; }
name_ok() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$ ]]; }

case "$cmd" in
  recent)
    docker compose exec -T postgres psql -U "$(env_get POSTGRES_USER opsagent)" -d "$(env_get POSTGRES_DB opsagent)" -At -F ' | ' -c \
      "select c.thread_id, coalesce(r.status, '-') from (select thread_id, max(checkpoint->>'ts') m from checkpoints
       group by thread_id order by m desc limit 10) c left join opsagent_approval_requests r on r.thread = c.thread_id
       order by c.m desc" ;;
  run)
    [[ "${a1:-}" =~ ^[A-Za-z0-9/_.:-]{1,200}$ ]] || { echo "usage: run THREAD" >&2; exit 2; }
    curl -fsS -H "Authorization: Bearer $(env_get OPSAGENT_API_TOKEN)" "http://127.0.0.1:8077/runs/$a1" ;;
  triage)
    name_ok "${a1:-}" || { echo "usage: triage CONTAINER [HOST]" >&2; exit 2; }
    if [ -n "${a2:-}" ]; then
      [ "$a2" = "$(env_get OPSAGENT_REMOTE_HOST)" ] || { echo "unknown host: only $(env_get OPSAGENT_REMOTE_HOST) is read-only here" >&2; exit 2; }
      exec docker compose run --rm -T agent triage --container "$a1" --host "$a2"
    fi
    exec docker compose run --rm -T agent triage --container "$a1" ;;
  doctor)
    exec docker compose run --rm -T agent doctor ;;
  *)
    echo "allowed: recent | run THREAD | triage CONTAINER [HOST] | doctor" >&2; exit 2 ;;
esac
