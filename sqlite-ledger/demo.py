#!/usr/bin/env python3
"""Run a minimal ledger scenario with production hardening features."""

from pathlib import Path

from ledger import Ledger, PostRequest


def cents(dollars: float) -> int:
    return int(round(dollars * 100))


def main() -> None:
    db_path = Path(__file__).parent / "ledger.db"
    db_path.unlink(missing_ok=True)

    ledger = Ledger(db_path)

    ledger.create_account("world", account_type="world")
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

    tx2 = ledger.post(
        "Initial funding (retry)",
        funding_lines,
        idempotency_key="fund-initial-001",
    )

    tx_ids = ledger.post_many(
        [
            PostRequest(
                "Alice pays Bob for coffee",
                [
                    ("alice", "credit", cents(5)),
                    ("bob", "debit", cents(5)),
                ],
                idempotency_key="batch-coffee-001",
            ),
            PostRequest(
                "Alice pays Bob for lunch",
                [
                    ("alice", "credit", cents(25)),
                    ("bob", "debit", cents(25)),
                ],
                idempotency_key="batch-lunch-001",
            ),
        ]
    )

    batches = ledger.build_merkle_batches(batch_size=2, include_partial=True)
    root, proof = ledger.merkle_proof(4)

    print("Idempotency:")
    print(f"  first post tx_id={tx1}, retry tx_id={tx2}, match={tx1 == tx2}")

    print("\nBatch post:")
    print(f"  tx_ids={tx_ids}")

    print("\nBalances (from cache):")
    for account in ledger.all_balances():
        print(f"  {account.name:8} ${account.balance_cents / 100:,.2f}")

    print("\nMerkle batches:")
    for batch in ledger.list_merkle_batches():
        print(
            f"  batch#{batch.id} seq {batch.from_seq}..{batch.to_seq} "
            f"root={batch.merkle_root[:12]}..."
        )
    print(f"  proof for seq=4 root={root[:12]}... steps={len(proof)}")

    print("\nIntegrity checks:")
    for check in ledger.run_integrity_checks():
        print(f"  {check}: OK")

    ledger.close()
    print(f"\nRun full CLI: python integrity.py {db_path.name}")


if __name__ == "__main__":
    main()
