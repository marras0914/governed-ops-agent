#!/bin/bash
# Puts the LangSmith API key in .env without showing it on screen or keeping it in shell history.
# Run on the staging box, or from another machine: ssh -t <box> "bash ~/governed-ops-agent/scripts/set-langsmith-key.sh"
set -e
cd "$(dirname "$0")/.."
touch .env
read -rsp "Paste the LangSmith API key (starts with lsv2_), then press Enter: " K
echo
if [ -z "$K" ]; then echo "Nothing entered; .env not changed."; exit 1; fi
case "$K" in
  lsv2_*) ;;
  *) unset K; echo "That doesn't look like a LangSmith key (they start with lsv2_). .env not changed."; exit 1 ;;
esac
read -rp "Is your LangSmith account in the EU region? [y/N] " EU
umask 077
grep -v -e '^LANGSMITH_API_KEY=' -e '^LANGSMITH_ENDPOINT=' .env > .env.tmp || true
printf 'LANGSMITH_API_KEY=%s\n' "$K" >> .env.tmp
unset K
case "$EU" in [yY]*) printf 'LANGSMITH_ENDPOINT=https://eu.api.smith.langchain.com\n' >> .env.tmp ;; esac
mv .env.tmp .env
echo "Saved to $(pwd)/.env"
