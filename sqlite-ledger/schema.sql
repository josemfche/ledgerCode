PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Accounts are identities that hold balances (derived from the journal).
CREATE TABLE accounts (
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- A transaction groups balanced journal lines (double-entry).
CREATE TABLE transactions (
  id          INTEGER PRIMARY KEY,
  description TEXT NOT NULL,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Append-only journal. Each row is one debit OR one credit line.
-- amount_cents is always positive; side tells you which way it flows.
CREATE TABLE journal_entries (
  id             INTEGER PRIMARY KEY,
  transaction_id INTEGER NOT NULL REFERENCES transactions(id),
  account_id     INTEGER NOT NULL REFERENCES accounts(id),
  side           TEXT NOT NULL CHECK (side IN ('debit', 'credit')),
  amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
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
