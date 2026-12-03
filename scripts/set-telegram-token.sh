#!/bin/bash
# Puts the Telegram bot token in .env without showing it on screen or keeping it in shell history.
# Run on the staging box, or from another machine: ssh -t <box> "bash ~/governed-ops-agent/scripts/set-telegram-token.sh"
set -e
cd "$(dirname "$0")/.."
touch .env
read -rsp "Paste the bot token from BotFather, then press Enter: " T
echo
if [ -z "$T" ]; then echo "Nothing entered; .env not changed."; exit 1; fi
case "$T" in
  [0-9]*:*) ;;
  *) unset T; echo "That doesn't look like a bot token (digits, a colon, then letters). .env not changed."; exit 1 ;;
esac
umask 077
grep -v '^TELEGRAM_BOT_TOKEN=' .env > .env.tmp || true
printf 'TELEGRAM_BOT_TOKEN=%s\n' "$T" >> .env.tmp
unset T
mv .env.tmp .env
echo "Saved to $(pwd)/.env"
