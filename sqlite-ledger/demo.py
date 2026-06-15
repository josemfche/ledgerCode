#!/usr/bin/env python3
"""Run a minimal ledger scenario: fund accounts, transfer, verify balances."""

from ledger import Ledger


def cents(dollars: float) -> int:
    return int(round(dollars * 100))


def main() -> None:
    ledger = Ledger("ledger.db")

    # `world` is the external source of funds (can hold a negative balance).
    ledger.create_account("world")
    ledger.create_account("alice")
    ledger.create_account("bob")

    # Mint and allocate: debits must equal credits.
    ledger.post(
        "Initial funding",
        [
            ("world", "credit", cents(1000)),
            ("alice", "debit", cents(600)),
            ("bob", "debit", cents(400)),
        ],
    )

    ledger.transfer(
        "Alice pays Bob for lunch",
        from_account="alice",
        to_account="bob",
        amount_cents=cents(25),
    )

    print("Balances:")
    for account in ledger.all_balances():
        print(f"  {account.name:8} ${account.balance_cents / 100:,.2f}")

    print("\nJournal (append-only):")
    for row in ledger.journal():
        sign = "+" if row["side"] == "debit" else "-"
        print(
            f"  tx#{row['tx_id']:02d} {row['account']:8} "
            f"{sign}${row['amount_cents'] / 100:,.2f}  {row['description']}"
        )

    # Prove append-only enforcement.
    try:
        ledger.conn.execute("DELETE FROM journal_entries WHERE id = 1")
        ledger.conn.commit()
        print("\nAppend-only check: FAILED (delete was allowed)")
    except Exception:
        print("\nAppend-only check: OK (delete blocked by trigger)")

    ledger.close()


if __name__ == "__main__":
    main()
