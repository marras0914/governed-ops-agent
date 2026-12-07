#!/bin/bash
# Makes a Docker host watchable read-only (docs/PORTING.md phase 3, docs/SECURITY.md). Run on the target as a user in
# the docker group; no sudo. From another machine: ssh <target> 'bash -s' -- STEP [ARG] < scripts/prepare-target.sh
#
#   proxy                 start docker-socket-proxy on 127.0.0.1:2375 (pinned by digest, POST=0), then check it
#   key 'PUBKEY' [FROM]   allow PUBKEY to forward that one port and nothing else (no shell, no command); FROM limits
#                         it to the runner's address
#   check                 reads pass, every change is refused (403)
#   undo                  remove the proxy and the key line
set -euo pipefail
DIR="$HOME/opsagent-readonly"
TAG="opsagent-readonly"   # the comment on the authorized_keys line, so undo finds exactly it
IMAGE="tecnativa/docker-socket-proxy:v0.5.0@sha256:1f5038b54f06c3e18422902cf00ba21803d1c97805aae032e5e6673d532d3459"
AK="$HOME/.ssh/authorized_keys"

check() {
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:2375/containers/json)
  [ "$code" = 200 ] || { echo "FAIL: listing containers gave $code"; exit 1; }
  local one; one=$(docker ps --format '{{.Names}}' | grep -v '^opsagent-' | head -1)
  for path in "containers/$one/restart" "containers/$one/stop" "containers/$one/kill" "containers/create" "images/create?fromImage=alpine"; do
    code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:2375/$path")
    [ "$code" = 403 ] || { echo "FAIL: POST /$path gave $code, expected 403"; exit 1; }
  done
  code=$(curl -s -o /dev/null -w '%{http_code}' -X DELETE "http://127.0.0.1:2375/containers/$one")
  [ "$code" = 403 ] || { echo "FAIL: DELETE gave $code, expected 403"; exit 1; }
  echo "ok: reads pass; restart, stop, kill, create, pull and delete are refused (403), tried on $one"
}

case "${1:-}" in
  proxy)
    mkdir -p "$DIR"
    cat > "$DIR/compose.yml" <<EOF
# Read-only Docker API for the ops agent's watcher. Localhost only; reached through a restricted SSH tunnel.
# Undo: bash prepare-target.sh undo (or docker compose -f $DIR/compose.yml down)
name: opsagent-readonly
services:
  proxy:
    image: $IMAGE
    container_name: opsagent-readonly-proxy
    restart: unless-stopped
    ports: ["127.0.0.1:2375:2375"]
    volumes: ["/var/run/docker.sock:/var/run/docker.sock:ro"]
    environment:
      CONTAINERS: 1
      POST: 0
    security_opt: ["no-new-privileges:true"]
EOF
    docker compose -f "$DIR/compose.yml" up -d
    sleep 2
    check ;;
  key)
    pub="${2:-}"; from="${3:-}"
    [[ "$pub" =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+ ]] || { echo "usage: key 'ssh-ed25519 AAAA...' [FROM]" >&2; exit 2; }
    opts='restrict,port-forwarding,permitopen="127.0.0.1:2375",command="/bin/false"'
    [ -z "$from" ] || opts="from=\"$from\",$opts"
    mkdir -p "$HOME/.ssh"; chmod 700 "$HOME/.ssh"; touch "$AK"; chmod 600 "$AK"
    cp "$AK" "$AK.bak-$(date +%Y%m%d-%H%M%S)"
    grep -v " $TAG\$" "$AK" > "$AK.tmp" || true
    echo "$opts $(echo "$pub" | awk '{print $1" "$2}') $TAG" >> "$AK.tmp"
    mv "$AK.tmp" "$AK"
    echo "ok: key added (one line ending in '$TAG'); a backup of the old file is next to it" ;;
  check) check ;;
  undo)
    [ -f "$DIR/compose.yml" ] && docker compose -f "$DIR/compose.yml" down || true
    if [ -f "$AK" ]; then cp "$AK" "$AK.bak-$(date +%Y%m%d-%H%M%S)"; grep -v " $TAG\$" "$AK" > "$AK.tmp" || true; mv "$AK.tmp" "$AK"; fi
    echo "ok: proxy removed, key line removed" ;;
  *) sed -n '2,10p' "$0" 2>/dev/null || echo "steps: proxy | key PUBKEY [FROM] | check | undo"; exit 2 ;;
esac
