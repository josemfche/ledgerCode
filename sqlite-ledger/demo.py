#!/usr/bin/env python3
"""Run a minimal ledger scenario with phase 1-3 features."""

from pathlib import Path

from ledger import Ledger


def cents(dollars: float) -> int:
    return int(round(dollars * 100))


def main() -> None:
    db_path = Path(__file__).parent / "ledger.db"
    db_path.unlink(missing_ok=True)

    ledger = Ledger(db_path)

    ledger.create_account("world")
    ledger.create_account("alice")
    ledger.create_account("bob")

    funding_lines = [
        ("world", "credit", cents(1000)),
        ("alice", "debit", cents(600)),
        ("bob", "debit", cents(400)),
    ]

    tx1 = ledger.post(
        "Initial funding",
        funding_lines,
        idempotency_key="fund-initial-001",
    )

    # Retry with same idempotency key — must not double-post.
    tx2 = ledger.post(
        "Initial funding (retry)",
        funding_lines,
        idempotency_key="fund-initial-001",
    )

    ledger.transfer(
        "Alice pays Bob for lunch",
        from_account="alice",
        to_account="bob",
        amount_cents=cents(25),
        idempotency_key="transfer-lunch-001",
    )

    print("Idempotency:")
    print(f"  first post tx_id={tx1}, retry tx_id={tx2}, match={tx1 == tx2}")

    print("\nBalances (from cache):")
    for account in ledger.all_balances():
        print(f"  {account.name:8} ${account.balance_cents / 100:,.2f}")

    print("\nJournal (append-only, hash-chained):")
    for row in ledger.journal():
        sign = "+" if row["side"] == "debit" else "-"
        key = row["idempotency_key"] or "-"
        print(
            f"  seq={row['seq']:02d} tx#{row['tx_id']} {row['account']:8} "
            f"{sign}${row['amount_cents'] / 100:,.2f}  "
            f"key={key}  hash={row['entry_hash'][:12]}..."
        )

    print("\nIntegrity checks:")
    try:
        ledger.verify_chain()
        print("  hash chain: OK")
    except Exception as exc:
        print(f"  hash chain: FAILED ({exc})")

    try:
        ledger.verify_cache()
        print("  balance cache: OK")
    except Exception as exc:
        print(f"  balance cache: FAILED ({exc})")

    try:
        ledger.conn.execute("DELETE FROM journal_entries WHERE id = 1")
        ledger.conn.commit()
        print("  append-only: FAILED (delete was allowed)")
    except Exception:
        print("  append-only: OK (delete blocked by trigger)")

    ledger.close()


if __name__ == "__main__":
    main()
