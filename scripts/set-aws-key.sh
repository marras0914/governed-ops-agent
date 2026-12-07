#!/bin/bash
# Puts this project's AWS key (Bedrock only, for the cloud fallback) in .env without showing it or keeping it in
# shell history. Run on the staging box, or: ssh -t <box> "bash ~/governed-ops-agent/scripts/set-aws-key.sh"
set -e
cd "$(dirname "$0")/.."
touch .env
read -rp "Access key ID (starts with AKIA): " ID
case "$ID" in AKIA*) ;; *) echo "That doesn't look like an access key ID. .env not changed."; exit 1 ;; esac
read -rsp "Secret access key (hidden), then Enter: " SECRET
echo
if [ ${#SECRET} -lt 30 ]; then unset SECRET; echo "That's too short for a secret access key. .env not changed."; exit 1; fi
read -rp "Region [us-east-2]: " REGION
REGION=${REGION:-us-east-2}
umask 077
grep -v -e '^AWS_ACCESS_KEY_ID=' -e '^AWS_SECRET_ACCESS_KEY=' -e '^AWS_REGION=' .env > .env.tmp || true
printf 'AWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s\nAWS_REGION=%s\n' "$ID" "$SECRET" "$REGION" >> .env.tmp
unset ID SECRET
mv .env.tmp .env
echo "Saved to $(pwd)/.env"
