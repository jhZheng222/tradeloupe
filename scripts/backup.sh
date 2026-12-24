#!/usr/bin/env bash
set -euo pipefail

umask 077
repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
backup_root="${QTRADER_BACKUP_ROOT:-$repo_dir/backups}"
timestamp="$(date -u '+%Y%m%dT%H%M%SZ')"
target="$backup_root/$timestamp"

mkdir -p "$target"

db_path="$repo_dir/user_data/tradesv3.dryrun.sqlite"
if [[ -f "$db_path" ]]; then
  if ! command -v sqlite3 >/dev/null; then
    echo "ERROR: sqlite3 is required for a consistent online backup." >&2
    exit 1
  fi
  sqlite3 "$db_path" ".backup '$target/tradesv3.dryrun.sqlite'"
fi

cp "$repo_dir/user_data/config.json" "$target/config.json"
cp -R "$repo_dir/user_data/strategies" "$target/strategies"

if [[ -f "$repo_dir/.env" ]]; then
  cp "$repo_dir/.env" "$target/runtime.env"
fi

printf '%s\n' "$target"

