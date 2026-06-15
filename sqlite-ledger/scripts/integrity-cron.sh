#!/usr/bin/env sh
# Example cron entry (daily at 02:15):
# 15 2 * * * /path/to/sqlite-ledger/scripts/integrity-cron.sh /path/to/ledger.db >> /var/log/ledger-integrity.log 2>&1

set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
DB_PATH="${1:-$ROOT/ledger.db}"

exec python "$ROOT/integrity.py" "$DB_PATH"
