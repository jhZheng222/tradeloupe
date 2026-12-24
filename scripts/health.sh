#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_dir"

env_value() {
  sed -n "s/^$1=//p" .env | tail -n 1
}

container_id="$(docker compose ps -q freqtrade)"
if [[ -z "$container_id" ]]; then
  echo "ERROR: freqtrade container is not running." >&2
  exit 1
fi

state="$(docker inspect --format '{{.State.Status}}' "$container_id")"
health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container_id")"

if [[ "$state" != "running" || "$health" == "unhealthy" ]]; then
  echo "ERROR: container state=$state health=$health" >&2
  exit 1
fi

curl --fail --silent --show-error --max-time 5 \
  http://127.0.0.1:8080/api/v1/ping >/dev/null

db_path="$repo_dir/user_data/tradesv3.dryrun.sqlite"
if [[ -f "$db_path" ]] && command -v sqlite3 >/dev/null; then
  integrity="$(sqlite3 "$db_path" 'PRAGMA quick_check;')"
  if [[ "$integrity" != "ok" ]]; then
    echo "ERROR: SQLite quick_check returned: $integrity" >&2
    exit 1
  fi
fi

gateway_status=disabled
compose_profiles=",$(env_value COMPOSE_PROFILES),"
if [[ "$compose_profiles" == *,feishu,* ]]; then
  gateway_id="$(docker compose --profile feishu ps -q feishu-gateway)"
  if [[ -z "$gateway_id" ]]; then
    echo "ERROR: Feishu profile is enabled but gateway is not running." >&2
    exit 1
  fi
  gateway_state="$(docker inspect --format '{{.State.Status}}' "$gateway_id")"
  gateway_health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$gateway_id")"
  if [[ "$gateway_state" != "running" || "$gateway_health" != "healthy" ]]; then
    echo "ERROR: Feishu gateway state=$gateway_state health=$gateway_health" >&2
    exit 1
  fi
  gateway_status=healthy
fi

echo "Healthy: container=$state health=$health api=ok database=ok feishu=$gateway_status"
