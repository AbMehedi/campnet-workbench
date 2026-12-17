#!/usr/bin/env bash
# Create annotation/labelstudio/.env with random secrets and the data folders (ADR 0009).
# Safe to re-run: it never overwrites an existing .env, and it only creates missing folders.
# Usage (inside annotation/labelstudio/):  ./init-env.sh you@example.org
set -euo pipefail
cd "$(dirname "$0")"

data_dir="${ANN_DATA_DIR:-../../var/annotation}"
mkdir -p "$data_dir"/ls/{ann1,ann2,ann3,adj} "$data_dir"/images
chmod 700 "$data_dir" "$data_dir"/ls "$data_dir"/ls/*

if [[ -e .env ]]; then
  echo ".env already exists: left unchanged."
  exit 0
fi
if [[ $# -ne 1 || "$1" != *@* ]]; then
  echo "usage: ./init-env.sh <admin email>   (your login on all four instances)" >&2
  exit 2
fi

secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(int(__import__("sys").argv[1])))' "$1"; }

umask 077
cat > .env <<EOF
# Secrets for the Label Studio instances. Git-ignored: never commit, never paste anywhere.
HOST_UID=$(id -u)
LS_ADMIN_EMAIL=$1
LS_ADMIN_PASSWORD=$(secret 18)
LS_ANN1_TOKEN=$(secret 30)
LS_ANN2_TOKEN=$(secret 30)
LS_ANN3_TOKEN=$(secret 30)
LS_ADJ_TOKEN=$(secret 30)
# Public HTTPS address of each instance, filled in after Tailscale is set up, e.g.
# LS_ANN1_URL=https://<machine>.<tailnet>.ts.net:8081
LS_ANN1_URL=
LS_ANN2_URL=
LS_ANN3_URL=
LS_ADJ_URL=
EOF
echo "Wrote .env (only you can read it). Your admin password is in it: LS_ADMIN_PASSWORD."
