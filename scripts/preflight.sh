#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
skip_binance=false

if [[ "${1:-}" == "--skip-binance" ]]; then
  skip_binance=true
fi

cd "$repo_dir"

env_value() {
  sed -n "s/^$1=//p" .env | tail -n 1
}

is_placeholder() {
  [[ -z "$1" || "$1" == replace-with* || "$1" == replace-before* ]]
}

command -v docker >/dev/null
docker compose version >/dev/null
python3 -m unittest discover -s tests >/dev/null
docker compose config --quiet

if [[ ! -f .env ]]; then
  echo "ERROR: .env is required. Start from .env.example." >&2
  exit 1
fi

if [[ -n "$(find .env -prune -perm -077 -print)" ]]; then
  echo "ERROR: .env must not be readable or writable by group/other users. Run: chmod 600 .env" >&2
  exit 1
fi

if is_placeholder "$(env_value FREQTRADE_API_PASSWORD)" || \
  is_placeholder "$(env_value FREQTRADE_API_JWT_SECRET)" || \
  is_placeholder "$(env_value FREQTRADE_API_WS_TOKEN)"; then
  echo "ERROR: .env still contains placeholder API credentials." >&2
  exit 1
fi

compose_profiles=",$(env_value COMPOSE_PROFILES),"
feishu_enabled="$(env_value FEISHU_ENABLED)"
if [[ "$compose_profiles" == *,feishu,* ]]; then
  if is_placeholder "$(env_value FEISHU_APP_ID)" || \
    is_placeholder "$(env_value FEISHU_APP_SECRET)"; then
    echo "ERROR: Feishu profile requires FEISHU_APP_ID and FEISHU_APP_SECRET." >&2
    exit 1
  fi
  allowed_chat_ids="$(env_value FEISHU_ALLOWED_CHAT_IDS)"
  allowed_open_ids="$(env_value FEISHU_ALLOWED_OPEN_IDS)"
  bind_token="$(env_value FEISHU_BIND_TOKEN)"
  if is_placeholder "$allowed_chat_ids" && is_placeholder "$allowed_open_ids"; then
    if is_placeholder "$bind_token" || [[ ${#bind_token} -lt 24 ]]; then
      echo "ERROR: Feishu requires an allowlist or a 24+ character bind token." >&2
      exit 1
    fi
    if [[ "$feishu_enabled" == true ]]; then
      echo "ERROR: Feishu notifications must stay disabled during binding." >&2
      exit 1
    fi
  elif ! is_placeholder "$bind_token"; then
    echo "ERROR: Clear FEISHU_BIND_TOKEN after configuring the allowlist." >&2
    exit 1
  fi
  if [[ "$feishu_enabled" == true ]] && \
    is_placeholder "$(env_value FEISHU_NOTIFY_CHAT_ID)"; then
    echo "ERROR: Feishu notifications require FEISHU_NOTIFY_CHAT_ID." >&2
    exit 1
  fi
  docker compose --profile feishu config --quiet
elif [[ "$feishu_enabled" == true ]]; then
  echo "ERROR: FEISHU_ENABLED=true requires COMPOSE_PROFILES=feishu." >&2
  exit 1
fi

if [[ "$skip_binance" == false ]]; then
  curl --fail --silent --show-error --max-time 10 \
    "https://api.binance.com/api/v3/exchangeInfo?symbol=DOGEUSDT" >/dev/null
fi

echo "Preflight passed."
