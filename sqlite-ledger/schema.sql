PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Accounts are identities that hold balances (derived from the journal).
CREATE TABLE accounts (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL UNIQUE,
  account_type TEXT NOT NULL DEFAULT 'asset'
    CHECK (account_type IN ('asset', 'liability', 'equity', 'revenue', 'expense', 'world')),
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Materialized balance cache (updated atomically with each post).
CREATE TABLE account_balances (
  account_id    INTEGER PRIMARY KEY REFERENCES accounts(id),
  balance_cents INTEGER NOT NULL DEFAULT 0,
  journal_seq   INTEGER NOT NULL DEFAULT 0,
  updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- A transaction groups balanced journal lines (double-entry).
CREATE TABLE transactions (
  id                     INTEGER PRIMARY KEY,
  description            TEXT NOT NULL,
  idempotency_key        TEXT UNIQUE,
  request_hash           TEXT,
  correlation_id         TEXT,
  actor                  TEXT,
  metadata               TEXT,
  effective_at           TEXT,
  reverses_transaction_id INTEGER REFERENCES transactions(id),
  created_at             TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_transactions_reverses ON transactions(reverses_transaction_id);

-- Pending balance holds (reserve, capture, release) without journal until capture.
CREATE TABLE holds (
  id                     INTEGER PRIMARY KEY,
  account_id             INTEGER NOT NULL REFERENCES accounts(id),
  amount_cents           INTEGER NOT NULL CHECK (amount_cents > 0),
  status                 TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'captured', 'released')),
  idempotency_key        TEXT UNIQUE,
  correlation_id         TEXT,
  actor                  TEXT,
  metadata               TEXT,
  capture_transaction_id INTEGER REFERENCES transactions(id),
  created_at             TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at             TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_holds_account_status ON holds(account_id, status);

-- Append-only journal. Each row is one debit OR one credit line.
CREATE TABLE journal_entries (
  id             INTEGER PRIMARY KEY,
  seq            INTEGER NOT NULL UNIQUE,
  transaction_id INTEGER NOT NULL REFERENCES transactions(id),
  account_id     INTEGER NOT NULL REFERENCES accounts(id),
  side           TEXT NOT NULL CHECK (side IN ('debit', 'credit')),
  amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
  prev_hash      TEXT NOT NULL,
  entry_hash     TEXT NOT NULL,
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_journal_account ON journal_entries(account_id);
CREATE INDEX idx_journal_tx ON journal_entries(transaction_id);

-- Enforce append-only semantics on the journal.
CREATE TRIGGER journal_no_update
BEFORE UPDATE ON journal_entries
BEGIN
  SELECT RAISE(ABORT, 'journal_entries is append-only');
END;

CREATE TRIGGER journal_no_delete
BEFORE DELETE ON journal_entries
BEGIN
  SELECT RAISE(ABORT, 'journal_entries is append-only');
END;

CREATE TRIGGER transactions_no_update
BEFORE UPDATE ON transactions
BEGIN
  SELECT RAISE(ABORT, 'transactions is append-only');
END;

CREATE TRIGGER transactions_no_delete
BEFORE DELETE ON transactions
BEGIN
  SELECT RAISE(ABORT, 'transactions is append-only');
END;

CREATE TRIGGER account_balances_no_delete
BEFORE DELETE ON account_balances
BEGIN
  SELECT RAISE(ABORT, 'account_balances is managed by the ledger');
END;

-- Merkle roots over contiguous journal seq ranges (built from entry_hash leaves).
CREATE TABLE merkle_batches (
  id          INTEGER PRIMARY KEY,
  from_seq    INTEGER NOT NULL,
  to_seq      INTEGER NOT NULL,
  merkle_root TEXT NOT NULL,
  built_at    TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (from_seq, to_seq)
);

CREATE INDEX idx_merkle_batches_to_seq ON merkle_batches(to_seq);

CREATE TRIGGER merkle_batches_no_update
BEFORE UPDATE ON merkle_batches
BEGIN
  SELECT RAISE(ABORT, 'merkle_batches is append-only');
END;

CREATE TRIGGER merkle_batches_no_delete
BEFORE DELETE ON merkle_batches
BEGIN
  SELECT RAISE(ABORT, 'merkle_batches is append-only');
END;

-- Schema version (singleton row). Fresh installs start at version 10.
CREATE TABLE schema_version (
  id      INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL
);

INSERT INTO schema_version (id, version) VALUES (1, 10);
