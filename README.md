# ledgerCode

Notes and a minimal **SQLite double-entry ledger** — an append-only journal with production-style hardening, kept intentionally small and runnable.

For background on ledger types and reference implementations (TigerBeetle, Formance, Fabric, BookKeeper), see [ledgers.md](./ledgers.md).

## What this is

A single-file SQLite ledger that:

- Records every change in an **append-only journal** (no updates/deletes)
- Enforces **double-entry accounting** (debits = credits per transaction)
- Derives balances from the journal, with an optional **materialized cache** for fast reads
- Supports **idempotent posting** for safe retries
- Chains journal entries with **SHA-256 hashes** for tamper detection
- Builds **Merkle batches** over entry hashes for efficient audit proofs

This is a learning/reference implementation — not a replacement for TigerBeetle or a distributed blockchain.

## Project layout

```
ledgerCode/
├── README.md
├── ledgers.md              # Ledger concepts + links to reference repos
└── sqlite-ledger/
    ├── schema.sql          # Tables, triggers, indexes
    ├── ledger.py           # Ledger API
    ├── demo.py             # Runnable example
    ├── integrity.py        # CLI integrity checks
    ├── test_ledger.py      # Pytest suite (24 tests)
    └── requirements-dev.txt
```

Reference repos (`tigerbeetle/`, `ledger/`, `fabric/`, `bookkeeper/`) are **not** included — clone them locally using the links in `ledgers.md`.

## Quick start

Requires Python 3.10+.

```bash
cd sqlite-ledger
python demo.py
```

Demo creates `ledger.db`, funds accounts, runs transfers, builds Merkle batches, and prints integrity results.

## Core concepts

| Concept | Table / field | Role |
|---------|---------------|------|
| Account | `accounts` | Named balance holder |
| Transaction | `transactions` | Groups balanced journal lines |
| Journal | `journal_entries` | Append-only log (source of truth) |
| Balance cache | `account_balances` | Fast reads, updated atomically on post |
| Hash chain | `seq`, `prev_hash`, `entry_hash` | Tamper-evident history |
| Merkle batch | `merkle_batches` | Root over a range of `entry_hash` values |

**Balance convention:** `balance = debits − credits`. A `world` account acts as the external funding source and typically holds a negative balance. All account balances sum to zero.

## API overview

```python
from ledger import Ledger, PostRequest

ledger = Ledger("ledger.db")
ledger.create_account("alice")

# Post a balanced transaction
ledger.post(
    "Fund alice",
    [("world", "credit", 100_00), ("alice", "debit", 100_00)],
    idempotency_key="fund-001",  # safe to retry with same key
)

# Transfer between accounts
ledger.transfer("Pay bob", "alice", "bob", 25_00, idempotency_key="pay-001")

# Batch multiple posts in one SQLite transaction
ledger.post_many([
    PostRequest("tx a", [("alice", "credit", 10), ("bob", "debit", 10)]),
    PostRequest("tx b", [("alice", "credit", 5), ("bob", "debit", 5)]),
])

# Read balances (from cache)
ledger.balance("alice")
ledger.all_balances()

# Integrity
ledger.verify_chain()
ledger.verify_cache()
ledger.verify_balanced()
ledger.verify_conservation()
ledger.build_merkle_batches(batch_size=1000, include_partial=True)
ledger.verify_merkle_batches()
root, proof = ledger.merkle_proof(seq=42)
```

Amounts are **integer cents** (`100_00` = $100.00).

## Production hardening (phases 1–5)

| Phase | Feature |
|-------|---------|
| 1 | Idempotency keys on `transactions` |
| 2 | Materialized `account_balances` cache |
| 3 | SHA-256 hash chain on `journal_entries` |
| 4 | Merkle batches + inclusion proofs |
| 5 | `post_many()` + `integrity.py` CLI |

## Integrity CLI

```bash
cd sqlite-ledger
python integrity.py ledger.db
python integrity.py ledger.db --check chain --check merkle
```

Checks:

- **chain** — hash chain intact
- **cache** — cached balances match journal sums
- **balanced** — every transaction debits = credits
- **conservation** — all balances sum to zero
- **merkle** — stored Merkle roots match recomputed values

Exit code `0` = all selected checks passed.

## Tests

```bash
cd sqlite-ledger
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -v
```

24 tests cover posting, transfers, idempotency, cache, hash chain, Merkle batches, batch posting, integrity checks, and append-only triggers.

## Design constraints

Built to stay on **SQLite only**:

- Single writer per database file
- Suitable for prototypes, local-first apps, embedded tools, single-node services
- Not designed for millions of TPS, multi-region HA, or permissioned blockchain consensus

The ledger **model** (append-only journal → derived state) is sound; scale-out would require a different storage engine underneath, not changes to the accounting rules.

## License

No license file yet — treat as reference code unless otherwise specified.
