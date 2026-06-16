# ledgerCode

Notes and a minimal **SQLite double-entry ledger** — an append-only journal with production-style hardening, kept intentionally small and runnable.

For background on ledger types and reference implementations (TigerBeetle, Formance, Fabric, BookKeeper), see [ledgers.md](./ledgers.md).

## What this is

A single-file SQLite ledger that:

- Records every change in an **append-only journal** (no updates/deletes)
- Enforces **double-entry accounting** (debits = credits per transaction)
- Derives balances from the journal, with a **materialized cache** for fast reads
- Supports **idempotent posting** with payload hashing for safe retries
- Rejects **overdrafts** and respects **pending holds** on spendable balance
- Chains journal entries with **SHA-256 hashes** for tamper detection
- Builds **Merkle batches** over entry hashes for efficient audit proofs
- Supports **reversals**, **two-phase holds**, **reporting**, and **operability** (backup, migrations, cache rebuild)

This is a learning/reference implementation — not a replacement for TigerBeetle or a distributed blockchain.

## Project layout

```
ledgerCode/
├── README.md
├── ledgers.md
└── sqlite-ledger/
    ├── schema.sql              # Tables, triggers, indexes
    ├── migrations.py           # Schema version + upgrade runner
    ├── migrations/             # Versioned SQL migrations
    ├── ledger.py               # Ledger API
    ├── demo.py                 # Runnable example
    ├── integrity.py            # CLI integrity checks
    ├── scripts/
    │   └── integrity-cron.sh   # Example cron wrapper
    ├── test_ledger.py          # Pytest suite (56 tests)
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
| Account | `accounts` | Named balance holder (`account_type`: `asset`, `world`, …) |
| Transaction | `transactions` | Groups journal lines; metadata, idempotency, reversals |
| Journal | `journal_entries` | Append-only log (source of truth) |
| Balance cache | `account_balances` | Fast reads, updated atomically on post |
| Hold | `holds` | Pending reserve; reduces available balance until capture/release |
| Hash chain | `seq`, `prev_hash`, `entry_hash` | Tamper-evident history |
| Merkle batch | `merkle_batches` | Root over a range of `entry_hash` values |
| Schema version | `schema_version` | Tracks DB migration version (currently 10) |

**Balance convention:** `balance = debits − credits`. A `world` account acts as the external funding source and typically holds a negative balance. All account balances sum to zero.

**Available balance:** `available_balance = balance − pending holds`.

## API overview

```python
from ledger import Ledger, PostRequest

ledger = Ledger("ledger.db")
ledger.create_account("world", account_type="world")
ledger.create_account("alice")

# Post a balanced transaction
ledger.post(
    "Fund alice",
    [("world", "credit", 100_00), ("alice", "debit", 100_00)],
    idempotency_key="fund-001",
    correlation_id="order-42",
    actor="payments-service",
    metadata={"order_id": "42"},
)

# Transfer between accounts
ledger.transfer("Pay bob", "alice", "bob", 25_00, idempotency_key="pay-001")

# Two-phase hold: reserve → capture or release
hold_id = ledger.place_hold("alice", 40_00)
ledger.capture_hold(hold_id, "bob", "checkout")
ledger.available_balance("alice")

# Reverse a posted transaction
tx = ledger.transfer("Pay bob", "alice", "bob", 10_00)
ledger.reverse(tx)

# Batch multiple posts in one SQLite transaction
ledger.post_many([
    PostRequest("tx a", [("alice", "credit", 10), ("bob", "debit", 10)]),
    PostRequest("tx b", [("alice", "credit", 5), ("bob", "debit", 5)]),
])

# Read balances
ledger.balance("alice")
ledger.balance_at("alice", as_of_seq=4)
ledger.all_balances()
ledger.trial_balance()
ledger.export_reconciliation(format="json")

# Integrity + Merkle
ledger.verify_chain()
ledger.verify_cache()
ledger.build_merkle_batches(batch_size=1000, include_partial=True)
ledger.export_merkle_anchor("anchor.json")

# Operability
ledger.schema_version       # 10
ledger.backup("ledger-copy.db")
ledger.rebuild_balances_from_journal()
```

Amounts are **integer cents** (`100_00` = $100.00).

Errors raise `LedgerError` with `.code`, `.message`, and `.details` (e.g. `INSUFFICIENT_FUNDS`, `IDEMPOTENCY_CONFLICT`).

## Production hardening (phases 1–10)

| Phase | Feature |
|-------|---------|
| 1 | Idempotency keys on `transactions` |
| 2 | Materialized `account_balances` cache |
| 3 | SHA-256 hash chain on `journal_entries` |
| 4 | Merkle batches + inclusion proofs |
| 5 | `post_many()` + `integrity.py` CLI |
| 6 | Account types, overdraft checks, `BEGIN IMMEDIATE` |
| 7 | `request_hash`, transaction metadata, structured errors |
| 8 | Reversals + two-phase holds |
| 9 | Point-in-time balance, paginated journal, trial balance export |
| 10 | Schema migrations, `backup()`, Merkle anchor, cache rebuild |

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

Scheduled check (cron example):

```bash
15 2 * * * /path/to/sqlite-ledger/scripts/integrity-cron.sh /path/to/ledger.db
```

## Tests

```bash
cd sqlite-ledger
python -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -v
```

56 tests cover posting, transfers, idempotency, account types, overdraft, holds, reversals, reporting, migrations, backup, Merkle batches, integrity checks, and append-only triggers.

## Design constraints

Built to stay on **SQLite only**:

- Single writer per database file
- Suitable for prototypes, local-first apps, embedded tools, single-node services
- Not designed for millions of TPS, multi-region HA, or permissioned blockchain consensus

The ledger **model** (append-only journal → derived state) is sound; scale-out would require a different storage engine underneath, not changes to the accounting rules.

## License

No license file yet — treat as reference code unless otherwise specified.
