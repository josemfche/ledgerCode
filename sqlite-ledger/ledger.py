#!/usr/bin/env python3
"""Minimal double-entry ledger on SQLite."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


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

    def create_account(self, name: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO accounts (name) VALUES (?)",
            (name,),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def post(
        self,
        description: str,
        lines: list[tuple[str, str, int]],
    ) -> int:
        """
        Post a balanced double-entry transaction.

        lines: list of (account_name, side, amount_cents)
               side is 'debit' or 'credit'
        """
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
                "INSERT INTO transactions (description) VALUES (?)",
                (description,),
            )
            tx_id = int(cur.lastrowid)

            self.conn.executemany(
                """
                INSERT INTO journal_entries (transaction_id, account_id, side, amount_cents)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (tx_id, account_ids[name], side, amount)
                    for name, side, amount in lines
                ],
            )
            self.conn.commit()
            return tx_id
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError(str(exc)) from exc

    def transfer(
        self,
        description: str,
        from_account: str,
        to_account: str,
        amount_cents: int,
    ) -> int:
        """Move money: debit destination, credit source (asset convention)."""
        return self.post(
            description,
            [
                (from_account, "credit", amount_cents),
                (to_account, "debit", amount_cents),
            ],
        )

    def balance(self, account_name: str) -> int:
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
            SELECT
              a.name,
              COALESCE(SUM(
                CASE
                  WHEN j.side = 'debit' THEN j.amount_cents
                  ELSE -j.amount_cents
                END
              ), 0) AS balance_cents
            FROM accounts a
            LEFT JOIN journal_entries j ON j.account_id = a.id
            GROUP BY a.id, a.name
            ORDER BY a.name
            """
        ).fetchall()
        return [
            AccountBalance(name=row["name"], balance_cents=int(row["balance_cents"]))
            for row in rows
        ]

    def journal(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT
              t.id AS tx_id,
              t.description,
              t.created_at,
              a.name AS account,
              j.side,
              j.amount_cents
            FROM journal_entries j
            JOIN transactions t ON t.id = j.transaction_id
            JOIN accounts a ON a.id = j.account_id
            ORDER BY j.id
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
