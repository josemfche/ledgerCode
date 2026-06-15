#!/usr/bin/env python3
"""Minimal double-entry ledger on SQLite."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
GENESIS_HASH = "0" * 64


class LedgerError(Exception):
    pass


@dataclass(frozen=True)
class AccountBalance:
    name: str
    balance_cents: int


class Ledger:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _entry_hash(
        seq: int,
        transaction_id: int,
        account_id: int,
        side: str,
        amount_cents: int,
        prev_hash: str,
    ) -> str:
        payload = (
            f"{seq}|{transaction_id}|{account_id}|{side}|{amount_cents}|{prev_hash}"
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    @staticmethod
    def _balance_delta(side: str, amount_cents: int) -> int:
        return amount_cents if side == "debit" else -amount_cents

    def _lookup_idempotency(self, idempotency_key: str) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM transactions WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return int(row["id"]) if row else None

    def _chain_tip(self) -> tuple[int, str]:
        row = self.conn.execute(
            """
            SELECT seq, entry_hash
            FROM journal_entries
            ORDER BY seq DESC
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return 0, GENESIS_HASH
        return int(row["seq"]), str(row["entry_hash"])

    def _update_balance_cache(
        self,
        account_id: int,
        side: str,
        amount_cents: int,
        journal_seq: int,
    ) -> None:
        delta = self._balance_delta(side, amount_cents)
        self.conn.execute(
            """
            UPDATE account_balances
            SET
              balance_cents = balance_cents + ?,
              journal_seq = ?,
              updated_at = datetime('now')
            WHERE account_id = ?
            """,
            (delta, journal_seq, account_id),
        )

    def create_account(self, name: str) -> int:
        try:
            cur = self.conn.execute(
                "INSERT INTO accounts (name) VALUES (?)",
                (name,),
            )
            account_id = int(cur.lastrowid)
            self.conn.execute(
                "INSERT INTO account_balances (account_id) VALUES (?)",
                (account_id,),
            )
            self.conn.commit()
            return account_id
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError(str(exc)) from exc

    def post(
        self,
        description: str,
        lines: list[tuple[str, str, int]],
        *,
        idempotency_key: str | None = None,
    ) -> int:
        """
        Post a balanced double-entry transaction.

        lines: list of (account_name, side, amount_cents)
               side is 'debit' or 'credit'
        """
        if idempotency_key:
            existing = self._lookup_idempotency(idempotency_key)
            if existing is not None:
                return existing

        if len(lines) < 2:
            raise LedgerError("a transaction needs at least two lines")

        debit_total = sum(amount for _, side, amount in lines if side == "debit")
        credit_total = sum(amount for _, side, amount in lines if side == "credit")

        if debit_total != credit_total:
            raise LedgerError(
                f"unbalanced transaction: debits={debit_total} credits={credit_total}"
            )

        if debit_total <= 0:
            raise LedgerError("transaction amount must be positive")

        account_ids: dict[str, int] = {}
        for name, side, amount in lines:
            if side not in ("debit", "credit"):
                raise LedgerError(f"invalid side: {side}")
            if amount <= 0:
                raise LedgerError("line amounts must be positive")

            if name not in account_ids:
                row = self.conn.execute(
                    "SELECT id FROM accounts WHERE name = ?",
                    (name,),
                ).fetchone()
                if row is None:
                    raise LedgerError(f"unknown account: {name}")
                account_ids[name] = int(row["id"])

        try:
            cur = self.conn.execute(
                """
                INSERT INTO transactions (description, idempotency_key)
                VALUES (?, ?)
                """,
                (description, idempotency_key),
            )
            tx_id = int(cur.lastrowid)

            seq, prev_hash = self._chain_tip()
            for name, side, amount in lines:
                seq += 1
                account_id = account_ids[name]
                entry_hash = self._entry_hash(
                    seq, tx_id, account_id, side, amount, prev_hash
                )
                self.conn.execute(
                    """
                    INSERT INTO journal_entries (
                      seq, transaction_id, account_id, side, amount_cents,
                      prev_hash, entry_hash
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (seq, tx_id, account_id, side, amount, prev_hash, entry_hash),
                )
                self._update_balance_cache(account_id, side, amount, seq)
                prev_hash = entry_hash

            self.conn.commit()
            return tx_id
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            if idempotency_key:
                existing = self._lookup_idempotency(idempotency_key)
                if existing is not None:
                    return existing
            raise LedgerError(str(exc)) from exc
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError(str(exc)) from exc

    def transfer(
        self,
        description: str,
        from_account: str,
        to_account: str,
        amount_cents: int,
        *,
        idempotency_key: str | None = None,
    ) -> int:
        """Move money: debit destination, credit source."""
        return self.post(
            description,
            [
                (from_account, "credit", amount_cents),
                (to_account, "debit", amount_cents),
            ],
            idempotency_key=idempotency_key,
        )

    def balance(self, account_name: str) -> int:
        row = self.conn.execute(
            """
            SELECT b.balance_cents
            FROM accounts a
            JOIN account_balances b ON b.account_id = a.id
            WHERE a.name = ?
            """,
            (account_name,),
        ).fetchone()

        if row is None:
            raise LedgerError(f"unknown account: {account_name}")

        return int(row["balance_cents"])

    def balance_from_journal(self, account_name: str) -> int:
        row = self.conn.execute(
            """
            SELECT
              COALESCE(SUM(
                CASE
                  WHEN j.side = 'debit' THEN j.amount_cents
                  ELSE -j.amount_cents
                END
              ), 0) AS balance_cents
            FROM accounts a
            LEFT JOIN journal_entries j ON j.account_id = a.id
            WHERE a.name = ?
            GROUP BY a.id, a.name
            """,
            (account_name,),
        ).fetchone()

        if row is None:
            raise LedgerError(f"unknown account: {account_name}")

        return int(row["balance_cents"])

    def all_balances(self) -> list[AccountBalance]:
        rows = self.conn.execute(
            """
            SELECT a.name, b.balance_cents
            FROM accounts a
            JOIN account_balances b ON b.account_id = a.id
            ORDER BY a.name
            """
        ).fetchall()
        return [
            AccountBalance(name=row["name"], balance_cents=int(row["balance_cents"]))
            for row in rows
        ]

    def verify_chain(self) -> None:
        rows = self.conn.execute(
            """
            SELECT seq, transaction_id, account_id, side, amount_cents,
                   prev_hash, entry_hash
            FROM journal_entries
            ORDER BY seq ASC
            """
        ).fetchall()

        expected_prev = GENESIS_HASH
        for row in rows:
            if row["prev_hash"] != expected_prev:
                raise LedgerError(
                    f"hash chain broken at seq {row['seq']}: prev_hash mismatch"
                )

            recomputed = self._entry_hash(
                int(row["seq"]),
                int(row["transaction_id"]),
                int(row["account_id"]),
                str(row["side"]),
                int(row["amount_cents"]),
                str(row["prev_hash"]),
            )
            if recomputed != row["entry_hash"]:
                raise LedgerError(
                    f"hash chain broken at seq {row['seq']}: entry_hash mismatch"
                )

            expected_prev = str(row["entry_hash"])

    def verify_cache(self) -> None:
        rows = self.conn.execute(
            """
            SELECT
              a.name,
              b.balance_cents AS cached,
              COALESCE(SUM(
                CASE
                  WHEN j.side = 'debit' THEN j.amount_cents
                  ELSE -j.amount_cents
                END
              ), 0) AS from_journal
            FROM accounts a
            JOIN account_balances b ON b.account_id = a.id
            LEFT JOIN journal_entries j ON j.account_id = a.id
            GROUP BY a.id, a.name, b.balance_cents
            """
        ).fetchall()

        for row in rows:
            if int(row["cached"]) != int(row["from_journal"]):
                raise LedgerError(
                    f"balance cache mismatch for {row['name']}: "
                    f"cache={row['cached']} journal={row['from_journal']}"
                )

    def journal(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT
              j.seq,
              t.id AS tx_id,
              t.description,
              t.idempotency_key,
              t.created_at,
              a.name AS account,
              j.side,
              j.amount_cents,
              j.entry_hash
            FROM journal_entries j
            JOIN transactions t ON t.id = j.transaction_id
            JOIN accounts a ON a.id = j.account_id
            ORDER BY j.seq
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
