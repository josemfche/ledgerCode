#!/usr/bin/env python3
"""CLI to verify ledger integrity."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ledger import Ledger, LedgerError

CHECKS = ("chain", "cache", "balanced", "conservation", "merkle")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run integrity checks against a SQLite ledger database.",
        epilog=(
            "Cron example: 15 2 * * * "
            "/path/to/sqlite-ledger/scripts/integrity-cron.sh "
            "/path/to/ledger.db >> /var/log/ledger-integrity.log 2>&1"
        ),
    )
    parser.add_argument(
        "db",
        nargs="?",
        default="ledger.db",
        help="Path to ledger SQLite database (default: ledger.db)",
    )
    parser.add_argument(
        "--check",
        action="append",
        choices=CHECKS,
        dest="checks",
        help="Run only selected checks (repeatable). Default: all checks.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"error: database not found: {db_path}", file=sys.stderr)
        return 1

    selected = set(args.checks or CHECKS)
    ledger = Ledger(db_path)

    failed = False
    for check in CHECKS:
        if check not in selected:
            continue
        try:
            if check == "chain":
                ledger.verify_chain()
            elif check == "cache":
                ledger.verify_cache()
            elif check == "balanced":
                ledger.verify_balanced()
            elif check == "conservation":
                ledger.verify_conservation()
            elif check == "merkle":
                ledger.verify_merkle_batches()
            print(f"[ok] {check}")
        except LedgerError as exc:
            failed = True
            print(f"[fail] {check}: {exc}", file=sys.stderr)

    ledger.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
