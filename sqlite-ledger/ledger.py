#!/usr/bin/env python3
"""Minimal double-entry ledger on SQLite."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, NamedTuple

from migrations import SCHEMA_VERSION, ensure_schema, get_schema_version

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()
GENESIS_HASH = "0" * 64
ACCOUNT_TYPES = frozenset(
    {"asset", "liability", "equity", "revenue", "expense", "world"}
)
NO_OVERDRAFT_TYPES = frozenset(
    {"asset", "liability", "equity", "revenue", "expense"}
)


class LedgerError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(message)


@dataclass(frozen=True)
class AccountBalance:
    name: str
    balance_cents: int


@dataclass(frozen=True)
class MerkleBatch:
    id: int
    from_seq: int
    to_seq: int
    merkle_root: str
    built_at: str


@dataclass(frozen=True)
class Hold:
    id: int
    account_name: str
    amount_cents: int
    status: str
    capture_transaction_id: int | None
    correlation_id: str | None
    actor: str | None
    metadata: dict[str, Any] | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class AccountJournalLine:
    seq: int
    tx_id: int
    description: str
    side: str
    amount_cents: int
    entry_hash: str
    created_at: str


@dataclass(frozen=True)
class AccountJournalPage:
    lines: list[AccountJournalLine]
    next_cursor: str | None


@dataclass(frozen=True)
class TrialBalanceEntry:
    name: str
    account_type: str
    balance_cents: int


@dataclass(frozen=True)
class TrialBalanceReport:
    entries: list[TrialBalanceEntry]
    total_cents: int


@dataclass(frozen=True)
class MerkleAnchor:
    exported_at: str
    batch_id: int
    from_seq: int
    to_seq: int
    merkle_root: str
    built_at: str


class PostRequest(NamedTuple):
    description: str
    lines: list[tuple[str, str, int]]
    idempotency_key: str | None = None
    correlation_id: str | None = None
    actor: str | None = None
    metadata: dict[str, Any] | None = None
    effective_at: str | None = None


class Ledger:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = Path(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._configure_connection()
        ensure_schema(self.conn, SCHEMA)
        self._configure_connection()

    @property
    def schema_version(self) -> int:
        return get_schema_version(self.conn)

    def _configure_connection(self) -> None:
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA synchronous = FULL")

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

    @staticmethod
    def _merkle_parent(left: str, right: str) -> str:
        return hashlib.sha256(f"{left}{right}".encode()).hexdigest()

    @classmethod
    def _merkle_root(cls, leaf_hashes: list[str]) -> str:
        if not leaf_hashes:
            raise LedgerError(
                "INVALID_REQUEST",
                "cannot build merkle root from empty leaves",
            )

        layer = leaf_hashes[:]
        while len(layer) > 1:
            if len(layer) % 2 == 1:
                layer.append(layer[-1])
            layer = [
                cls._merkle_parent(layer[index], layer[index + 1])
                for index in range(0, len(layer), 2)
            ]
        return layer[0]

    @staticmethod
    def _request_hash(description: str, lines: list[tuple[str, str, int]]) -> str:
        payload = description + "|" + "|".join(
            f"{name}:{side}:{amount}" for name, side, amount in lines
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def _lookup_idempotent_transaction(self, idempotency_key: str) -> sqlite3.Row | None:
        return self.conn.execute(
            """
            SELECT id, request_hash
            FROM transactions
            WHERE idempotency_key = ?
            """,
            (idempotency_key,),
        ).fetchone()

    def _resolve_idempotency(
        self,
        idempotency_key: str,
        request_hash: str,
    ) -> int | None:
        row = self._lookup_idempotent_transaction(idempotency_key)
        if row is None:
            return None

        stored_hash = row["request_hash"]
        if stored_hash != request_hash:
            raise LedgerError(
                "IDEMPOTENCY_CONFLICT",
                f"idempotency key {idempotency_key!r} already used with different payload",
                details={
                    "idempotency_key": idempotency_key,
                    "existing_tx_id": int(row["id"]),
                },
            )

        return int(row["id"])

    def _pending_hold_total(self, account_id: int) -> int:
        row = self.conn.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0) AS held
            FROM holds
            WHERE account_id = ? AND status = 'pending'
            """,
            (account_id,),
        ).fetchone()
        return int(row["held"])

    def _account_id_by_name(self, account_name: str) -> int:
        row = self.conn.execute(
            "SELECT id FROM accounts WHERE name = ?",
            (account_name,),
        ).fetchone()
        if row is None:
            raise LedgerError(
                "UNKNOWN_ACCOUNT",
                f"unknown account: {account_name}",
                details={"account": account_name},
            )
        return int(row["id"])

    def _lookup_hold_idempotency(self, idempotency_key: str) -> int | None:
        row = self.conn.execute(
            "SELECT id FROM holds WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return int(row["id"]) if row else None

    def _hold_row_to_hold(self, row: sqlite3.Row) -> Hold:
        metadata = json.loads(row["metadata"]) if row["metadata"] else None
        return Hold(
            id=int(row["id"]),
            account_name=str(row["account_name"]),
            amount_cents=int(row["amount_cents"]),
            status=str(row["status"]),
            capture_transaction_id=(
                int(row["capture_transaction_id"])
                if row["capture_transaction_id"] is not None
                else None
            ),
            correlation_id=row["correlation_id"],
            actor=row["actor"],
            metadata=metadata,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _get_hold_row(self, hold_id: int) -> sqlite3.Row:
        row = self.conn.execute(
            """
            SELECT
              h.id, a.name AS account_name, h.amount_cents, h.status,
              h.capture_transaction_id, h.correlation_id, h.actor,
              h.metadata, h.created_at, h.updated_at
            FROM holds h
            JOIN accounts a ON a.id = h.account_id
            WHERE h.id = ?
            """,
            (hold_id,),
        ).fetchone()
        if row is None:
            raise LedgerError(
                "UNKNOWN_HOLD",
                f"unknown hold: {hold_id}",
                details={"hold_id": hold_id},
            )
        return row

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

    def _last_batched_seq(self) -> int:
        row = self.conn.execute(
            "SELECT MAX(to_seq) AS last_seq FROM merkle_batches"
        ).fetchone()
        if row is None or row["last_seq"] is None:
            return 0
        return int(row["last_seq"])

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

    def _resolve_account_ids(self, lines: list[tuple[str, str, int]]) -> dict[str, int]:
        account_ids: dict[str, int] = {}
        for name, side, amount in lines:
            if side not in ("debit", "credit"):
                raise LedgerError("INVALID_SIDE", f"invalid side: {side}")
            if amount <= 0:
                raise LedgerError(
                    "INVALID_AMOUNT",
                    "line amounts must be positive",
                )

            if name not in account_ids:
                row = self.conn.execute(
                    "SELECT id FROM accounts WHERE name = ?",
                    (name,),
                ).fetchone()
                if row is None:
                    raise LedgerError(
                        "UNKNOWN_ACCOUNT",
                        f"unknown account: {name}",
                        details={"account": name},
                    )
                account_ids[name] = int(row["id"])
        return account_ids

    def _validate_lines(self, lines: list[tuple[str, str, int]]) -> None:
        if len(lines) < 2:
            raise LedgerError(
                "INVALID_TRANSACTION",
                "a transaction needs at least two lines",
            )

        debit_total = sum(amount for _, side, amount in lines if side == "debit")
        credit_total = sum(amount for _, side, amount in lines if side == "credit")

        if debit_total != credit_total:
            raise LedgerError(
                "UNBALANCED_TRANSACTION",
                f"unbalanced transaction: debits={debit_total} credits={credit_total}",
                details={"debits": debit_total, "credits": credit_total},
            )

        if debit_total <= 0:
            raise LedgerError(
                "INVALID_TRANSACTION",
                "transaction amount must be positive",
            )

    def _check_balance_policy(
        self,
        lines: list[tuple[str, str, int]],
        account_ids: dict[str, int],
    ) -> None:
        net_deltas: dict[int, int] = {}
        for name, side, amount in lines:
            account_id = account_ids[name]
            delta = self._balance_delta(side, amount)
            net_deltas[account_id] = net_deltas.get(account_id, 0) + delta

        for account_id, delta in net_deltas.items():
            row = self.conn.execute(
                """
                SELECT a.name, a.account_type, b.balance_cents
                FROM accounts a
                JOIN account_balances b ON b.account_id = a.id
                WHERE a.id = ?
                """,
                (account_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(
                    "INTERNAL_ERROR",
                    f"missing balance row for account_id={account_id}",
                )

            account_type = str(row["account_type"])
            if account_type not in NO_OVERDRAFT_TYPES:
                continue

            balance = int(row["balance_cents"])
            held = self._pending_hold_total(account_id)
            projected = balance + delta
            if projected < 0:
                raise LedgerError(
                    "INSUFFICIENT_FUNDS",
                    f"insufficient funds on {row['name']}: "
                    f"balance={balance} delta={delta}",
                    details={
                        "account": str(row["name"]),
                        "balance_cents": balance,
                        "delta": delta,
                    },
                )

            if delta < 0 and (balance - held + delta) < 0:
                raise LedgerError(
                    "INSUFFICIENT_FUNDS",
                    f"insufficient available funds on {row['name']}: "
                    f"balance={balance} held={held} delta={delta}",
                    details={
                        "account": str(row["name"]),
                        "balance_cents": balance,
                        "held_cents": held,
                        "delta": delta,
                    },
                )

    def _insert_post(
        self,
        description: str,
        lines: list[tuple[str, str, int]],
        account_ids: dict[str, int],
        *,
        idempotency_key: str | None,
        request_hash: str | None,
        correlation_id: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
        effective_at: str | None = None,
        reverses_transaction_id: int | None = None,
    ) -> int:
        self._check_balance_policy(lines, account_ids)

        metadata_json = json.dumps(metadata, sort_keys=True) if metadata else None
        cur = self.conn.execute(
            """
            INSERT INTO transactions (
              description, idempotency_key, request_hash,
              correlation_id, actor, metadata, effective_at,
              reverses_transaction_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                description,
                idempotency_key,
                request_hash,
                correlation_id,
                actor,
                metadata_json,
                effective_at,
                reverses_transaction_id,
            ),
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

        return tx_id

    def create_account(self, name: str, *, account_type: str = "asset") -> int:
        if account_type not in ACCOUNT_TYPES:
            raise LedgerError(
                "INVALID_ACCOUNT_TYPE",
                f"invalid account_type: {account_type}",
                details={"account_type": account_type},
            )

        try:
            cur = self.conn.execute(
                "INSERT INTO accounts (name, account_type) VALUES (?, ?)",
                (name, account_type),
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
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def post(
        self,
        description: str,
        lines: list[tuple[str, str, int]],
        *,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
        effective_at: str | None = None,
    ) -> int:
        """
        Post a balanced double-entry transaction.

        lines: list of (account_name, side, amount_cents)
               side is 'debit' or 'credit'
        """
        request_hash = (
            self._request_hash(description, lines) if idempotency_key else None
        )
        if idempotency_key and request_hash is not None:
            existing = self._resolve_idempotency(idempotency_key, request_hash)
            if existing is not None:
                return existing

        self._validate_lines(lines)
        account_ids = self._resolve_account_ids(lines)

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            tx_id = self._insert_post(
                description,
                lines,
                account_ids,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                correlation_id=correlation_id,
                actor=actor,
                metadata=metadata,
                effective_at=effective_at,
            )
            self.conn.commit()
            return tx_id
        except LedgerError:
            self.conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            if idempotency_key and request_hash is not None:
                existing = self._resolve_idempotency(idempotency_key, request_hash)
                if existing is not None:
                    return existing
            raise LedgerError("DB_CONFLICT", str(exc)) from exc
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def post_many(self, items: list[PostRequest]) -> list[int]:
        """Post multiple transactions in a single SQLite transaction."""
        if not items:
            return []

        tx_ids: list[int] = []
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            for item in items:
                request_hash = (
                    self._request_hash(item.description, item.lines)
                    if item.idempotency_key
                    else None
                )
                if item.idempotency_key and request_hash is not None:
                    existing = self._resolve_idempotency(
                        item.idempotency_key, request_hash
                    )
                    if existing is not None:
                        tx_ids.append(existing)
                        continue

                self._validate_lines(item.lines)
                account_ids = self._resolve_account_ids(item.lines)
                tx_ids.append(
                    self._insert_post(
                        item.description,
                        item.lines,
                        account_ids,
                        idempotency_key=item.idempotency_key,
                        request_hash=request_hash,
                        correlation_id=item.correlation_id,
                        actor=item.actor,
                        metadata=item.metadata,
                        effective_at=item.effective_at,
                    )
                )

            self.conn.commit()
            return tx_ids
        except LedgerError:
            self.conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            raise LedgerError("DB_CONFLICT", str(exc)) from exc
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def transfer(
        self,
        description: str,
        from_account: str,
        to_account: str,
        amount_cents: int,
        *,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
        effective_at: str | None = None,
    ) -> int:
        """Move money: debit destination, credit source."""
        return self.post(
            description,
            [
                (from_account, "credit", amount_cents),
                (to_account, "debit", amount_cents),
            ],
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            actor=actor,
            metadata=metadata,
            effective_at=effective_at,
        )

    def reverse(
        self,
        tx_id: int,
        *,
        description: str | None = None,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
        effective_at: str | None = None,
    ) -> int:
        """Post mirror journal lines linked to the original transaction."""
        orig_tx = self.conn.execute(
            "SELECT id, reverses_transaction_id FROM transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        if orig_tx is None:
            raise LedgerError(
                "UNKNOWN_TRANSACTION",
                f"unknown transaction: {tx_id}",
                details={"tx_id": tx_id},
            )
        if orig_tx["reverses_transaction_id"] is not None:
            raise LedgerError(
                "INVALID_REQUEST",
                "cannot reverse a reversal transaction",
                details={"tx_id": tx_id},
            )

        rows = self.conn.execute(
            """
            SELECT a.name, j.side, j.amount_cents
            FROM journal_entries j
            JOIN accounts a ON a.id = j.account_id
            WHERE j.transaction_id = ?
            ORDER BY j.seq ASC
            """,
            (tx_id,),
        ).fetchall()
        if not rows:
            raise LedgerError(
                "INVALID_REQUEST",
                f"transaction {tx_id} has no journal lines",
                details={"tx_id": tx_id},
            )

        mirror_lines = [
            (
                str(row["name"]),
                "credit" if row["side"] == "debit" else "debit",
                int(row["amount_cents"]),
            )
            for row in rows
        ]
        desc = description or f"Reversal of transaction {tx_id}"
        request_hash = (
            self._request_hash(desc, mirror_lines) if idempotency_key else None
        )

        reversal_row = self.conn.execute(
            """
            SELECT id, request_hash
            FROM transactions
            WHERE reverses_transaction_id = ?
            """,
            (tx_id,),
        ).fetchone()
        if reversal_row is not None:
            if request_hash is not None and reversal_row["request_hash"] == request_hash:
                return int(reversal_row["id"])
            raise LedgerError(
                "ALREADY_REVERSED",
                f"transaction {tx_id} was already reversed",
                details={
                    "tx_id": tx_id,
                    "reversal_tx_id": int(reversal_row["id"]),
                },
            )

        if idempotency_key and request_hash is not None:
            existing = self._resolve_idempotency(idempotency_key, request_hash)
            if existing is not None:
                return existing

        self._validate_lines(mirror_lines)
        account_ids = self._resolve_account_ids(mirror_lines)

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            reversal_tx_id = self._insert_post(
                desc,
                mirror_lines,
                account_ids,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                correlation_id=correlation_id,
                actor=actor,
                metadata=metadata,
                effective_at=effective_at,
                reverses_transaction_id=tx_id,
            )
            self.conn.commit()
            return reversal_tx_id
        except LedgerError:
            self.conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            if idempotency_key and request_hash is not None:
                existing = self._resolve_idempotency(idempotency_key, request_hash)
                if existing is not None:
                    return existing
            raise LedgerError("DB_CONFLICT", str(exc)) from exc
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def place_hold(
        self,
        account_name: str,
        amount_cents: int,
        *,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        """Reserve funds without posting to the journal."""
        if amount_cents <= 0:
            raise LedgerError(
                "INVALID_AMOUNT",
                "hold amount must be positive",
            )

        if idempotency_key:
            existing = self._lookup_hold_idempotency(idempotency_key)
            if existing is not None:
                return existing

        account_id = self._account_id_by_name(account_name)
        if self.available_balance(account_name) < amount_cents:
            balance = self.balance(account_name)
            held = self._pending_hold_total(account_id)
            raise LedgerError(
                "INSUFFICIENT_FUNDS",
                f"insufficient available funds on {account_name}: "
                f"balance={balance} held={held} requested={amount_cents}",
                details={
                    "account": account_name,
                    "balance_cents": balance,
                    "held_cents": held,
                    "requested_cents": amount_cents,
                },
            )

        metadata_json = json.dumps(metadata, sort_keys=True) if metadata else None
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            cur = self.conn.execute(
                """
                INSERT INTO holds (
                  account_id, amount_cents, idempotency_key,
                  correlation_id, actor, metadata
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    amount_cents,
                    idempotency_key,
                    correlation_id,
                    actor,
                    metadata_json,
                ),
            )
            hold_id = int(cur.lastrowid)
            self.conn.commit()
            return hold_id
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            if idempotency_key:
                existing = self._lookup_hold_idempotency(idempotency_key)
                if existing is not None:
                    return existing
            raise LedgerError("DB_CONFLICT", str(exc)) from exc
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def capture_hold(
        self,
        hold_id: int,
        to_account: str,
        description: str,
        *,
        idempotency_key: str | None = None,
        correlation_id: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
        effective_at: str | None = None,
    ) -> int:
        """Capture a pending hold by posting a transfer and marking the hold captured."""
        hold_row = self._get_hold_row(hold_id)
        from_account = str(hold_row["account_name"])
        amount_cents = int(hold_row["amount_cents"])

        if hold_row["status"] == "captured":
            capture_tx_id = hold_row["capture_transaction_id"]
            if capture_tx_id is not None:
                return int(capture_tx_id)
            raise LedgerError(
                "INVALID_HOLD_STATE",
                f"hold {hold_id} is captured without a transaction",
                details={"hold_id": hold_id},
            )

        if hold_row["status"] != "pending":
            raise LedgerError(
                "INVALID_HOLD_STATE",
                f"hold {hold_id} is not pending (status={hold_row['status']})",
                details={"hold_id": hold_id, "status": str(hold_row["status"])},
            )

        lines = [
            (from_account, "credit", amount_cents),
            (to_account, "debit", amount_cents),
        ]
        request_hash = (
            self._request_hash(description, lines) if idempotency_key else None
        )
        if idempotency_key and request_hash is not None:
            existing = self._resolve_idempotency(idempotency_key, request_hash)
            if existing is not None:
                try:
                    self.conn.execute("BEGIN IMMEDIATE")
                    cur = self.conn.execute(
                        """
                        UPDATE holds
                        SET
                          status = 'captured',
                          capture_transaction_id = ?,
                          updated_at = datetime('now')
                        WHERE id = ? AND status = 'pending'
                        """,
                        (existing, hold_id),
                    )
                    if cur.rowcount == 0:
                        refreshed = self._get_hold_row(hold_id)
                        if (
                            refreshed["status"] == "captured"
                            and int(refreshed["capture_transaction_id"]) == existing
                        ):
                            self.conn.rollback()
                            return existing
                        raise LedgerError(
                            "INVALID_HOLD_STATE",
                            f"hold {hold_id} is not pending",
                            details={"hold_id": hold_id},
                        )
                    self.conn.commit()
                    return existing
                except LedgerError:
                    self.conn.rollback()
                    raise
                except sqlite3.Error as exc:
                    self.conn.rollback()
                    raise LedgerError("DB_ERROR", str(exc)) from exc

        self._validate_lines(lines)
        account_ids = self._resolve_account_ids(lines)

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            tx_id = self._insert_post(
                description,
                lines,
                account_ids,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                correlation_id=correlation_id,
                actor=actor,
                metadata=metadata,
                effective_at=effective_at,
            )
            cur = self.conn.execute(
                """
                UPDATE holds
                SET
                  status = 'captured',
                  capture_transaction_id = ?,
                  updated_at = datetime('now')
                WHERE id = ? AND status = 'pending'
                """,
                (tx_id, hold_id),
            )
            if cur.rowcount == 0:
                raise LedgerError(
                    "INVALID_HOLD_STATE",
                    f"hold {hold_id} is not pending",
                    details={"hold_id": hold_id},
                )
            self.conn.commit()
            return tx_id
        except LedgerError:
            self.conn.rollback()
            raise
        except sqlite3.IntegrityError as exc:
            self.conn.rollback()
            if idempotency_key and request_hash is not None:
                existing = self._resolve_idempotency(idempotency_key, request_hash)
                if existing is not None:
                    return existing
            raise LedgerError("DB_CONFLICT", str(exc)) from exc
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def release_hold(self, hold_id: int) -> int:
        """Release a pending hold without posting to the journal."""
        hold_row = self._get_hold_row(hold_id)
        if hold_row["status"] == "released":
            return hold_id
        if hold_row["status"] != "pending":
            raise LedgerError(
                "INVALID_HOLD_STATE",
                f"hold {hold_id} is not pending (status={hold_row['status']})",
                details={"hold_id": hold_id, "status": str(hold_row["status"])},
            )

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            cur = self.conn.execute(
                """
                UPDATE holds
                SET status = 'released', updated_at = datetime('now')
                WHERE id = ? AND status = 'pending'
                """,
                (hold_id,),
            )
            if cur.rowcount == 0:
                raise LedgerError(
                    "INVALID_HOLD_STATE",
                    f"hold {hold_id} is not pending",
                    details={"hold_id": hold_id},
                )
            self.conn.commit()
            return hold_id
        except LedgerError:
            self.conn.rollback()
            raise
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def get_hold(self, hold_id: int) -> Hold:
        return self._hold_row_to_hold(self._get_hold_row(hold_id))

    def available_balance(self, account_name: str) -> int:
        account_id = self._account_id_by_name(account_name)
        return self.balance(account_name) - self._pending_hold_total(account_id)

    @staticmethod
    def _encode_cursor(seq: int) -> str:
        return base64.urlsafe_b64encode(str(seq).encode()).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(cursor: str) -> int:
        padding = "=" * (-len(cursor) % 4)
        return int(base64.urlsafe_b64decode(cursor + padding).decode())

    def balance_at(self, account_name: str, *, as_of_seq: int | None = None) -> int:
        """Point-in-time balance from journal replay up to as_of_seq (inclusive)."""
        if as_of_seq is not None and as_of_seq < 0:
            raise LedgerError(
                "INVALID_REQUEST",
                "as_of_seq must be non-negative",
                details={"as_of_seq": as_of_seq},
            )

        if as_of_seq is None:
            return self.balance_from_journal(account_name)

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
            LEFT JOIN journal_entries j
              ON j.account_id = a.id AND j.seq <= ?
            WHERE a.name = ?
            GROUP BY a.id, a.name
            """,
            (as_of_seq, account_name),
        ).fetchone()

        if row is None:
            raise LedgerError(
                "UNKNOWN_ACCOUNT",
                f"unknown account: {account_name}",
                details={"account": account_name},
            )

        return int(row["balance_cents"])

    def journal_for_account(
        self,
        account_name: str,
        *,
        limit: int = 50,
        after_seq: int | None = None,
        before_seq: int | None = None,
        cursor: str | None = None,
    ) -> AccountJournalPage:
        """Paginated journal lines for one account."""
        if limit <= 0:
            raise LedgerError(
                "INVALID_REQUEST",
                "limit must be positive",
                details={"limit": limit},
            )

        if cursor is not None:
            if after_seq is not None:
                raise LedgerError(
                    "INVALID_REQUEST",
                    "use either cursor or after_seq, not both",
                )
            after_seq = self._decode_cursor(cursor)

        if after_seq is not None and after_seq < 0:
            raise LedgerError(
                "INVALID_REQUEST",
                "after_seq must be non-negative",
                details={"after_seq": after_seq},
            )
        if before_seq is not None and before_seq < 0:
            raise LedgerError(
                "INVALID_REQUEST",
                "before_seq must be non-negative",
                details={"before_seq": before_seq},
            )

        account_id = self._account_id_by_name(account_name)
        conditions = ["j.account_id = ?"]
        params: list[Any] = [account_id]

        if after_seq is not None:
            conditions.append("j.seq > ?")
            params.append(after_seq)
        if before_seq is not None:
            conditions.append("j.seq < ?")
            params.append(before_seq)

        params.append(limit + 1)
        where_clause = " AND ".join(conditions)
        rows = self.conn.execute(
            f"""
            SELECT
              j.seq,
              t.id AS tx_id,
              t.description,
              j.side,
              j.amount_cents,
              j.entry_hash,
              j.created_at
            FROM journal_entries j
            JOIN transactions t ON t.id = j.transaction_id
            WHERE {where_clause}
            ORDER BY j.seq ASC
            LIMIT ?
            """,
            params,
        ).fetchall()

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        lines = [
            AccountJournalLine(
                seq=int(row["seq"]),
                tx_id=int(row["tx_id"]),
                description=str(row["description"]),
                side=str(row["side"]),
                amount_cents=int(row["amount_cents"]),
                entry_hash=str(row["entry_hash"]),
                created_at=str(row["created_at"]),
            )
            for row in page_rows
        ]
        next_cursor = (
            self._encode_cursor(lines[-1].seq) if has_more and lines else None
        )
        return AccountJournalPage(lines=lines, next_cursor=next_cursor)

    def trial_balance(self) -> TrialBalanceReport:
        """All account balances; total_cents should be zero in a closed ledger."""
        rows = self.conn.execute(
            """
            SELECT a.name, a.account_type, b.balance_cents
            FROM accounts a
            JOIN account_balances b ON b.account_id = a.id
            ORDER BY a.name ASC
            """
        ).fetchall()
        entries = [
            TrialBalanceEntry(
                name=str(row["name"]),
                account_type=str(row["account_type"]),
                balance_cents=int(row["balance_cents"]),
            )
            for row in rows
        ]
        total_cents = sum(entry.balance_cents for entry in entries)
        return TrialBalanceReport(entries=entries, total_cents=total_cents)

    def export_reconciliation(self, *, format: Literal["json", "csv"] = "json") -> str:
        """Export trial balance for reconciliation."""
        report = self.trial_balance()
        if format == "json":
            return json.dumps(
                {
                    "accounts": [
                        {
                            "name": entry.name,
                            "account_type": entry.account_type,
                            "balance_cents": entry.balance_cents,
                        }
                        for entry in report.entries
                    ],
                    "total_cents": report.total_cents,
                },
                indent=2,
                sort_keys=True,
            )

        if format == "csv":
            lines = ["account,account_type,balance_cents"]
            for entry in report.entries:
                lines.append(
                    f"{entry.name},{entry.account_type},{entry.balance_cents}"
                )
            lines.append(f"TOTAL,,{report.total_cents}")
            return "\n".join(lines) + "\n"

        raise LedgerError(
            "INVALID_REQUEST",
            f"unsupported export format: {format}",
            details={"format": format},
        )

    def backup(self, dest_path: str | Path) -> Path:
        """Copy the database to dest_path using SQLite VACUUM INTO."""
        if str(self.db_path) == ":memory:":
            raise LedgerError(
                "INVALID_REQUEST",
                "cannot backup an in-memory database",
            )

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()

        escaped = str(dest.resolve()).replace("'", "''")
        try:
            self.conn.execute(f"VACUUM INTO '{escaped}'")
        except sqlite3.Error as exc:
            raise LedgerError(
                "BACKUP_FAILED",
                f"backup failed: {exc}",
                details={"dest": str(dest)},
            ) from exc

        return dest

    def rebuild_balances_from_journal(self) -> int:
        """Rebuild account_balances from the journal. Returns rows updated."""
        rows = self.conn.execute(
            """
            SELECT
              a.id AS account_id,
              COALESCE(SUM(
                CASE
                  WHEN j.side = 'debit' THEN j.amount_cents
                  ELSE -j.amount_cents
                END
              ), 0) AS balance_cents,
              COALESCE(MAX(j.seq), 0) AS journal_seq
            FROM accounts a
            LEFT JOIN journal_entries j ON j.account_id = a.id
            GROUP BY a.id
            """
        ).fetchall()

        try:
            self.conn.execute("BEGIN IMMEDIATE")
            for row in rows:
                self.conn.execute(
                    """
                    UPDATE account_balances
                    SET
                      balance_cents = ?,
                      journal_seq = ?,
                      updated_at = datetime('now')
                    WHERE account_id = ?
                    """,
                    (
                        int(row["balance_cents"]),
                        int(row["journal_seq"]),
                        int(row["account_id"]),
                    ),
                )
            self.conn.commit()
            return len(rows)
        except sqlite3.Error as exc:
            self.conn.rollback()
            raise LedgerError("DB_ERROR", str(exc)) from exc

    def export_merkle_anchor(self, dest_path: str | Path) -> MerkleAnchor:
        """Write the latest Merkle batch root to an external JSON anchor file."""
        batches = self.list_merkle_batches()
        if not batches:
            raise LedgerError(
                "INVALID_REQUEST",
                "no merkle batches to anchor",
            )

        latest = batches[-1]
        exported_at = (
            datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        )
        anchor = MerkleAnchor(
            exported_at=exported_at,
            batch_id=latest.id,
            from_seq=latest.from_seq,
            to_seq=latest.to_seq,
            merkle_root=latest.merkle_root,
            built_at=latest.built_at,
        )

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(
                {
                    "exported_at": anchor.exported_at,
                    "batch_id": anchor.batch_id,
                    "from_seq": anchor.from_seq,
                    "to_seq": anchor.to_seq,
                    "merkle_root": anchor.merkle_root,
                    "built_at": anchor.built_at,
                    "schema_version": self.schema_version,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        return anchor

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
            raise LedgerError(
                "UNKNOWN_ACCOUNT",
                f"unknown account: {account_name}",
                details={"account": account_name},
            )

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
            raise LedgerError(
                "UNKNOWN_ACCOUNT",
                f"unknown account: {account_name}",
                details={"account": account_name},
            )

        return int(row["balance_cents"])

    def get_transaction(self, tx_id: int) -> dict[str, Any]:
        row = self.conn.execute(
            """
            SELECT
              id, description, idempotency_key, request_hash,
              correlation_id, actor, metadata, effective_at,
              reverses_transaction_id, created_at
            FROM transactions
            WHERE id = ?
            """,
            (tx_id,),
        ).fetchone()
        if row is None:
            raise LedgerError(
                "UNKNOWN_TRANSACTION",
                f"unknown transaction: {tx_id}",
                details={"tx_id": tx_id},
            )

        metadata = json.loads(row["metadata"]) if row["metadata"] else None
        return {
            "id": int(row["id"]),
            "description": str(row["description"]),
            "idempotency_key": row["idempotency_key"],
            "request_hash": row["request_hash"],
            "correlation_id": row["correlation_id"],
            "actor": row["actor"],
            "metadata": metadata,
            "effective_at": row["effective_at"],
            "reverses_transaction_id": (
                int(row["reverses_transaction_id"])
                if row["reverses_transaction_id"] is not None
                else None
            ),
            "created_at": str(row["created_at"]),
        }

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
                    "INTEGRITY_ERROR",
                    f"hash chain broken at seq {row['seq']}: prev_hash mismatch",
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
                    "INTEGRITY_ERROR",
                    f"hash chain broken at seq {row['seq']}: entry_hash mismatch",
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
                    "INTEGRITY_ERROR",
                    f"balance cache mismatch for {row['name']}: "
                    f"cache={row['cached']} journal={row['from_journal']}",
                )

    def verify_balanced(self) -> None:
        rows = self.conn.execute(
            """
            SELECT
              transaction_id,
              SUM(CASE WHEN side = 'debit' THEN amount_cents ELSE 0 END) AS debits,
              SUM(CASE WHEN side = 'credit' THEN amount_cents ELSE 0 END) AS credits
            FROM journal_entries
            GROUP BY transaction_id
            HAVING debits != credits
            """
        ).fetchall()

        if rows:
            tx_id = int(rows[0]["transaction_id"])
            raise LedgerError(
                "INTEGRITY_ERROR",
                f"unbalanced transaction in journal: tx_id={tx_id}",
            )

    def verify_conservation(self) -> None:
        total = sum(account.balance_cents for account in self.all_balances())
        if total != 0:
            raise LedgerError(
                "INTEGRITY_ERROR",
                f"balances do not sum to zero: total={total}",
            )

    def _entry_hashes_for_range(self, from_seq: int, to_seq: int) -> list[str]:
        rows = self.conn.execute(
            """
            SELECT entry_hash
            FROM journal_entries
            WHERE seq BETWEEN ? AND ?
            ORDER BY seq ASC
            """,
            (from_seq, to_seq),
        ).fetchall()

        if not rows:
            raise LedgerError(
                "INTEGRITY_ERROR",
                f"no journal entries for seq {from_seq}..{to_seq}",
            )

        hashes = [str(row["entry_hash"]) for row in rows]
        expected_count = to_seq - from_seq + 1
        if len(hashes) != expected_count:
            raise LedgerError(
                "INTEGRITY_ERROR",
                f"missing journal entries in seq range {from_seq}..{to_seq}",
            )
        return hashes

    def build_merkle_batches(
        self,
        batch_size: int = 1000,
        *,
        include_partial: bool = False,
    ) -> int:
        if batch_size <= 0:
            raise LedgerError(
                "INVALID_REQUEST",
                "batch_size must be positive",
            )

        batches_created = 0
        while True:
            from_seq = self._last_batched_seq() + 1
            rows = self.conn.execute(
                """
                SELECT seq, entry_hash
                FROM journal_entries
                WHERE seq >= ?
                ORDER BY seq ASC
                LIMIT ?
                """,
                (from_seq, batch_size),
            ).fetchall()

            if not rows:
                break
            if len(rows) < batch_size and not include_partial:
                break

            leaf_hashes = [str(row["entry_hash"]) for row in rows]
            to_seq = int(rows[-1]["seq"])
            root = self._merkle_root(leaf_hashes)

            self.conn.execute(
                """
                INSERT INTO merkle_batches (from_seq, to_seq, merkle_root)
                VALUES (?, ?, ?)
                """,
                (from_seq, to_seq, root),
            )
            self.conn.commit()
            batches_created += 1

            if len(rows) < batch_size:
                break

        return batches_created

    def list_merkle_batches(self) -> list[MerkleBatch]:
        rows = self.conn.execute(
            """
            SELECT id, from_seq, to_seq, merkle_root, built_at
            FROM merkle_batches
            ORDER BY from_seq ASC
            """
        ).fetchall()
        return [
            MerkleBatch(
                id=int(row["id"]),
                from_seq=int(row["from_seq"]),
                to_seq=int(row["to_seq"]),
                merkle_root=str(row["merkle_root"]),
                built_at=str(row["built_at"]),
            )
            for row in rows
        ]

    def verify_merkle_batches(self) -> None:
        for batch in self.list_merkle_batches():
            leaf_hashes = self._entry_hashes_for_range(batch.from_seq, batch.to_seq)
            recomputed = self._merkle_root(leaf_hashes)
            if recomputed != batch.merkle_root:
                raise LedgerError(
                    "INTEGRITY_ERROR",
                    f"merkle batch {batch.id} root mismatch for "
                    f"seq {batch.from_seq}..{batch.to_seq}",
                )

    def merkle_proof(self, seq: int) -> tuple[str, list[tuple[str, str]]]:
        batch_row = self.conn.execute(
            """
            SELECT from_seq, to_seq, merkle_root
            FROM merkle_batches
            WHERE ? BETWEEN from_seq AND to_seq
            ORDER BY from_seq ASC
            LIMIT 1
            """,
            (seq,),
        ).fetchone()

        if batch_row is None:
            raise LedgerError(
                "INTEGRITY_ERROR",
                f"seq {seq} is not covered by any merkle batch",
            )

        from_seq = int(batch_row["from_seq"])
        to_seq = int(batch_row["to_seq"])
        leaf_hashes = self._entry_hashes_for_range(from_seq, to_seq)
        index = seq - from_seq
        if index < 0 or index >= len(leaf_hashes):
            raise LedgerError(
                "INTEGRITY_ERROR",
                f"seq {seq} is outside batch range",
            )

        proof: list[tuple[str, str]] = []
        layer = leaf_hashes[:]
        current_index = index

        while len(layer) > 1:
            if len(layer) % 2 == 1:
                layer.append(layer[-1])

            sibling_index = (
                current_index - 1 if current_index % 2 == 1 else current_index + 1
            )
            if sibling_index >= len(layer):
                sibling_index = current_index

            side = "left" if current_index % 2 == 1 else "right"
            proof.append((layer[sibling_index], side))

            layer = [
                self._merkle_parent(layer[i], layer[i + 1])
                for i in range(0, len(layer), 2)
            ]
            current_index //= 2

        return str(batch_row["merkle_root"]), proof

    def run_integrity_checks(
        self,
        *,
        chain: bool = True,
        cache: bool = True,
        balanced: bool = True,
        conservation: bool = True,
        merkle: bool = True,
    ) -> list[str]:
        checks: list[tuple[str, object]] = []
        if chain:
            checks.append(("chain", self.verify_chain))
        if cache:
            checks.append(("cache", self.verify_cache))
        if balanced:
            checks.append(("balanced", self.verify_balanced))
        if conservation:
            checks.append(("conservation", self.verify_conservation))
        if merkle:
            checks.append(("merkle", self.verify_merkle_batches))

        passed: list[str] = []
        for name, fn in checks:
            fn()
            passed.append(name)
        return passed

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
