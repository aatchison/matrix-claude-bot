#!/usr/bin/env bash
# Register a user on the dev Synapse: scripts/dev-register.sh <localpart> <password> [--admin]
set -euo pipefail
user="$1"; pass="$2"; admin="${3:-}"
flag="--no-admin"; [[ "$admin" == "--admin" ]] && flag="--admin"
docker compose exec -T synapse register_new_matrix_user \
  -c /config/homeserver.yaml -u "$user" -p "$pass" "$flag" http://localhost:8008
