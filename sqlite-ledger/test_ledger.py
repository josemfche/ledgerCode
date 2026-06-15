"""Tests for the SQLite double-entry ledger."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from ledger import GENESIS_HASH, Ledger, LedgerError, PostRequest
from migrations import SCHEMA_VERSION


@pytest.fixture
def ledger() -> Ledger:
    db = Ledger(":memory:")
    db.create_account("world", account_type="world")
    db.create_account("alice")
    db.create_account("bob")
    yield db
    db.close()


def fund(
    ledger: Ledger,
    amount: int,
    *,
    idempotency_key: str | None = None,
) -> int:
    return ledger.post(
        "fund",
        [
            ("world", "credit", amount),
            ("alice", "debit", amount),
        ],
        idempotency_key=idempotency_key,
    )


class TestPosting:
    def test_balanced_post_updates_balances(self, ledger: Ledger) -> None:
        fund(ledger, 100)

        assert ledger.balance("alice") == 100
        assert ledger.balance("world") == -100

    def test_unbalanced_post_is_rejected(self, ledger: Ledger) -> None:
        with pytest.raises(LedgerError, match="unbalanced transaction"):
            ledger.post(
                "bad",
                [
                    ("alice", "debit", 50),
                    ("bob", "credit", 40),
                ],
            )

    def test_unknown_account_is_rejected(self, ledger: Ledger) -> None:
        with pytest.raises(LedgerError, match="unknown account"):
            ledger.post(
                "bad",
                [
                    ("ghost", "debit", 10),
                    ("bob", "credit", 10),
                ],
            )

    def test_single_line_post_is_rejected(self, ledger: Ledger) -> None:
        with pytest.raises(LedgerError, match="at least two lines"):
            ledger.post("bad", [("alice", "debit", 10)])


class TestTransfer:
    def test_transfer_moves_balance(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 30)

        assert ledger.balance("alice") == 70
        assert ledger.balance("bob") == 30
        assert ledger.balance("world") == -100

    def test_transfer_rejects_insufficient_funds(self, ledger: Ledger) -> None:
        fund(ledger, 100)

        with pytest.raises(LedgerError, match="insufficient funds on alice"):
            ledger.transfer("pay", "alice", "bob", 150)

        assert ledger.balance("alice") == 100
        assert ledger.balance("bob") == 0


class TestAccountTypes:
    def test_create_account_with_type(self, ledger: Ledger) -> None:
        escrow_id = ledger.create_account("escrow", account_type="liability")

        row = ledger.conn.execute(
            "SELECT account_type FROM accounts WHERE id = ?",
            (escrow_id,),
        ).fetchone()

        assert row["account_type"] == "liability"

    def test_invalid_account_type_is_rejected(self, ledger: Ledger) -> None:
        with pytest.raises(LedgerError, match="invalid account_type"):
            ledger.create_account("bad", account_type="crypto")

    def test_world_can_go_negative(self, ledger: Ledger) -> None:
        fund(ledger, 500)

        assert ledger.balance("world") == -500

    def test_liability_rejects_overdraft(self, ledger: Ledger) -> None:
        ledger.create_account("escrow", account_type="liability")

        with pytest.raises(LedgerError, match="insufficient funds on escrow"):
            ledger.post(
                "drain escrow",
                [
                    ("escrow", "credit", 10),
                    ("world", "debit", 10),
                ],
            )


class TestBalancePolicy:
    def test_post_rejects_insufficient_funds(self, ledger: Ledger) -> None:
        fund(ledger, 50)

        with pytest.raises(LedgerError, match="insufficient funds on alice"):
            ledger.post(
                "overspend",
                [
                    ("alice", "credit", 60),
                    ("bob", "debit", 60),
                ],
            )

        assert ledger.balance("alice") == 50

    def test_post_many_rolls_back_on_insufficient_funds(self, ledger: Ledger) -> None:
        fund(ledger, 100)

        with pytest.raises(LedgerError, match="insufficient funds on alice"):
            ledger.post_many(
                [
                    PostRequest(
                        "good",
                        [("alice", "credit", 10), ("bob", "debit", 10)],
                    ),
                    PostRequest(
                        "bad",
                        [("alice", "credit", 200), ("bob", "debit", 200)],
                    ),
                ]
            )

        assert ledger.balance("alice") == 100
        assert ledger.balance("bob") == 0


class TestPostMany:
    def test_posts_multiple_transactions_atomically(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        tx_ids = ledger.post_many(
            [
                PostRequest(
                    "pay 1",
                    [("alice", "credit", 10), ("bob", "debit", 10)],
                    "batch-1",
                ),
                PostRequest(
                    "pay 2",
                    [("alice", "credit", 5), ("bob", "debit", 5)],
                    "batch-2",
                ),
            ]
        )

        assert tx_ids == [2, 3]
        assert ledger.balance("alice") == 85
        assert ledger.balance("bob") == 15

    def test_post_many_rolls_back_on_failure(self, ledger: Ledger) -> None:
        fund(ledger, 100)

        with pytest.raises(LedgerError, match="unbalanced transaction"):
            ledger.post_many(
                [
                    PostRequest(
                        "good",
                        [("alice", "credit", 10), ("bob", "debit", 10)],
                    ),
                    PostRequest(
                        "bad",
                        [("alice", "debit", 10), ("bob", "credit", 9)],
                    ),
                ]
            )

        assert ledger.balance("alice") == 100
        assert ledger.balance("bob") == 0


class TestIdempotency:
    def test_retry_returns_same_tx_and_does_not_double_post(
        self, ledger: Ledger
    ) -> None:
        tx1 = fund(ledger, 100, idempotency_key="fund-001")
        tx2 = fund(ledger, 100, idempotency_key="fund-001")

        assert tx1 == tx2
        assert ledger.balance("alice") == 100

    def test_transfer_idempotency(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        tx1 = ledger.transfer(
            "pay", "alice", "bob", 25, idempotency_key="xfer-001"
        )
        tx2 = ledger.transfer(
            "pay", "alice", "bob", 25, idempotency_key="xfer-001"
        )

        assert tx1 == tx2
        assert ledger.balance("alice") == 75
        assert ledger.balance("bob") == 25

    def test_idempotency_conflict_on_payload_mismatch(self, ledger: Ledger) -> None:
        fund(ledger, 100, idempotency_key="fund-001")

        with pytest.raises(LedgerError, match="already used with different payload") as exc:
            fund(ledger, 200, idempotency_key="fund-001")

        assert exc.value.code == "IDEMPOTENCY_CONFLICT"
        assert ledger.balance("alice") == 100

    def test_post_many_idempotency_conflict_rolls_back(self, ledger: Ledger) -> None:
        fund(ledger, 100)

        with pytest.raises(LedgerError, match="already used with different payload"):
            ledger.post_many(
                [
                    PostRequest(
                        "pay",
                        [("alice", "credit", 10), ("bob", "debit", 10)],
                        "batch-conflict",
                    ),
                    PostRequest(
                        "pay retry",
                        [("alice", "credit", 20), ("bob", "debit", 20)],
                        "batch-conflict",
                    ),
                ]
            )

        assert ledger.balance("alice") == 100
        assert ledger.balance("bob") == 0


class TestTransactionMetadata:
    def test_metadata_persisted_on_post(self, ledger: Ledger) -> None:
        tx_id = ledger.post(
            "fund",
            [
                ("world", "credit", 100),
                ("alice", "debit", 100),
            ],
            idempotency_key="fund-meta-001",
            correlation_id="corr-123",
            actor="system",
            metadata={"source": "test", "amount_usd": 1.0},
            effective_at="2026-06-15T12:00:00Z",
        )

        tx = ledger.get_transaction(tx_id)

        assert tx["idempotency_key"] == "fund-meta-001"
        assert tx["request_hash"] == Ledger._request_hash(
            "fund",
            [("world", "credit", 100), ("alice", "debit", 100)],
        )
        assert tx["correlation_id"] == "corr-123"
        assert tx["actor"] == "system"
        assert tx["metadata"] == {"amount_usd": 1.0, "source": "test"}
        assert tx["effective_at"] == "2026-06-15T12:00:00Z"

    def test_post_many_persists_metadata(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        tx_ids = ledger.post_many(
            [
                PostRequest(
                    "pay",
                    [("alice", "credit", 10), ("bob", "debit", 10)],
                    idempotency_key="meta-batch-1",
                    correlation_id="corr-a",
                    actor="alice",
                    metadata={"memo": "coffee"},
                ),
            ]
        )

        tx = ledger.get_transaction(tx_ids[0])
        assert tx["correlation_id"] == "corr-a"
        assert tx["actor"] == "alice"
        assert tx["metadata"] == {"memo": "coffee"}


class TestStructuredErrors:
    def test_insufficient_funds_has_error_code(self, ledger: Ledger) -> None:
        fund(ledger, 50)

        with pytest.raises(LedgerError, match="insufficient funds on alice") as exc:
            ledger.transfer("pay", "alice", "bob", 60)

        assert exc.value.code == "INSUFFICIENT_FUNDS"
        assert exc.value.details["account"] == "alice"

    def test_unknown_account_has_error_code(self, ledger: Ledger) -> None:
        with pytest.raises(LedgerError, match="unknown account") as exc:
            ledger.post(
                "bad",
                [("ghost", "debit", 10), ("bob", "credit", 10)],
            )

        assert exc.value.code == "UNKNOWN_ACCOUNT"


class TestReversals:
    def test_reverse_posts_mirror_lines_and_links_original(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        original_tx = ledger.transfer("pay", "alice", "bob", 30)

        reversal_tx = ledger.reverse(original_tx, description="undo pay")

        original = ledger.get_transaction(original_tx)
        reversal = ledger.get_transaction(reversal_tx)

        assert reversal["reverses_transaction_id"] == original_tx
        assert ledger.balance("alice") == 100
        assert ledger.balance("bob") == 0

        original_lines = ledger.conn.execute(
            """
            SELECT a.name, j.side, j.amount_cents
            FROM journal_entries j
            JOIN accounts a ON a.id = j.account_id
            WHERE j.transaction_id = ?
            ORDER BY j.seq
            """,
            (original_tx,),
        ).fetchall()
        reversal_lines = ledger.conn.execute(
            """
            SELECT a.name, j.side, j.amount_cents
            FROM journal_entries j
            JOIN accounts a ON a.id = j.account_id
            WHERE j.transaction_id = ?
            ORDER BY j.seq
            """,
            (reversal_tx,),
        ).fetchall()

        assert len(original_lines) == len(reversal_lines)
        for orig, rev in zip(original_lines, reversal_lines, strict=True):
            assert orig["name"] == rev["name"]
            assert orig["amount_cents"] == rev["amount_cents"]
            assert orig["side"] != rev["side"]

    def test_cannot_reverse_twice(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        original_tx = ledger.transfer("pay", "alice", "bob", 20)
        ledger.reverse(original_tx)

        with pytest.raises(LedgerError, match="already reversed") as exc:
            ledger.reverse(original_tx)

        assert exc.value.code == "ALREADY_REVERSED"

    def test_reverse_idempotency(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        original_tx = ledger.transfer("pay", "alice", "bob", 15)

        tx1 = ledger.reverse(
            original_tx,
            idempotency_key="reverse-001",
        )
        tx2 = ledger.reverse(
            original_tx,
            idempotency_key="reverse-001",
        )

        assert tx1 == tx2
        assert ledger.balance("alice") == 100


class TestHolds:
    def test_place_hold_reduces_available_balance(self, ledger: Ledger) -> None:
        fund(ledger, 100)

        hold_id = ledger.place_hold("alice", 40)

        assert ledger.balance("alice") == 100
        assert ledger.available_balance("alice") == 60
        hold = ledger.get_hold(hold_id)
        assert hold.status == "pending"
        assert hold.amount_cents == 40

    def test_cannot_spend_held_funds(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.place_hold("alice", 80)

        with pytest.raises(LedgerError, match="insufficient available funds"):
            ledger.transfer("pay", "alice", "bob", 50)

        assert ledger.balance("alice") == 100

    def test_capture_hold_posts_transfer(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        hold_id = ledger.place_hold("alice", 30)

        tx_id = ledger.capture_hold(
            hold_id,
            "bob",
            "capture hold",
            idempotency_key="capture-001",
        )

        assert ledger.balance("alice") == 70
        assert ledger.balance("bob") == 30
        assert ledger.available_balance("alice") == 70

        hold = ledger.get_hold(hold_id)
        assert hold.status == "captured"
        assert hold.capture_transaction_id == tx_id

    def test_release_hold_frees_available_balance(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        hold_id = ledger.place_hold("alice", 60)

        assert ledger.available_balance("alice") == 40

        ledger.release_hold(hold_id)

        assert ledger.available_balance("alice") == 100
        assert ledger.get_hold(hold_id).status == "released"
        ledger.transfer("pay", "alice", "bob", 50)
        assert ledger.balance("alice") == 50

    def test_hold_lifecycle(self, ledger: Ledger) -> None:
        fund(ledger, 200)
        hold_id = ledger.place_hold(
            "alice",
            75,
            idempotency_key="hold-001",
            correlation_id="order-9",
            metadata={"order_id": "9"},
        )
        retry_hold = ledger.place_hold(
            "alice",
            75,
            idempotency_key="hold-001",
        )

        assert hold_id == retry_hold
        assert ledger.available_balance("alice") == 125

        tx_id = ledger.capture_hold(
            hold_id,
            "bob",
            "order capture",
            idempotency_key="capture-9",
        )
        retry_tx = ledger.capture_hold(
            hold_id,
            "bob",
            "order capture",
            idempotency_key="capture-9",
        )

        assert tx_id == retry_tx
        assert ledger.get_hold(hold_id).status == "captured"
        assert ledger.balance("bob") == 75


class TestReporting:
    def test_balance_at_matches_journal_replay(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 30)

        assert ledger.balance_at("alice", as_of_seq=2) == 100
        assert ledger.balance_at("alice", as_of_seq=4) == 70
        assert ledger.balance_at("bob", as_of_seq=4) == 30
        assert ledger.balance_at("alice") == ledger.balance_from_journal("alice")

    def test_journal_for_account_pagination(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay 1", "alice", "bob", 10)
        ledger.transfer("pay 2", "alice", "bob", 15)

        page1 = ledger.journal_for_account("alice", limit=2)
        assert len(page1.lines) == 2
        assert page1.next_cursor is not None

        page2 = ledger.journal_for_account(
            "alice",
            limit=2,
            cursor=page1.next_cursor,
        )
        assert len(page2.lines) == 1
        assert page2.next_cursor is None
        assert [line.seq for line in page1.lines + page2.lines] == [2, 3, 5]

    def test_journal_for_account_seq_range(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay 1", "alice", "bob", 10)
        ledger.transfer("pay 2", "alice", "bob", 15)

        page = ledger.journal_for_account("alice", after_seq=2, before_seq=4)
        assert len(page.lines) == 1
        assert page.lines[0].description == "pay 1"

    def test_trial_balance_sums_to_zero(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 25)

        report = ledger.trial_balance()

        assert report.total_cents == 0
        balances = {entry.name: entry.balance_cents for entry in report.entries}
        assert balances["alice"] == 75
        assert balances["bob"] == 25
        assert balances["world"] == -100

    def test_export_reconciliation_json(self, ledger: Ledger) -> None:
        fund(ledger, 50)

        exported = json.loads(ledger.export_reconciliation(format="json"))

        assert exported["total_cents"] == 0
        assert {row["name"] for row in exported["accounts"]} == {
            "alice",
            "bob",
            "world",
        }

    def test_export_reconciliation_csv(self, ledger: Ledger) -> None:
        fund(ledger, 50)

        exported = ledger.export_reconciliation(format="csv")

        assert exported.startswith("account,account_type,balance_cents\n")
        assert "alice,asset,50" in exported
        assert exported.endswith("TOTAL,,0\n")


class TestOperability:
    def test_fresh_database_has_schema_version(self, ledger: Ledger) -> None:
        assert ledger.schema_version == SCHEMA_VERSION

    def test_migrate_legacy_database_without_schema_version(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "legacy.db"
        ledger = Ledger(db_path)
        ledger.create_account("world", account_type="world")
        ledger.create_account("alice")
        fund(ledger, 25)
        ledger.conn.execute("DROP TABLE schema_version")
        ledger.conn.commit()
        ledger.close()

        upgraded = Ledger(db_path)
        assert upgraded.schema_version == SCHEMA_VERSION
        assert upgraded.balance("alice") == 25

    def test_backup_creates_database_copy(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.db"
        backup_path = tmp_path / "backup.db"
        ledger = Ledger(db_path)
        ledger.create_account("world", account_type="world")
        ledger.create_account("alice")
        fund(ledger, 40)

        ledger.backup(backup_path)
        ledger.close()

        restored = Ledger(backup_path)
        assert restored.balance("alice") == 40
        restored.close()

    def test_rebuild_balances_from_journal_repairs_cache(
        self, ledger: Ledger
    ) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 20)

        ledger.conn.execute(
            """
            UPDATE account_balances
            SET balance_cents = 0
            WHERE account_id = (
              SELECT id FROM accounts WHERE name = 'alice'
            )
            """
        )
        ledger.conn.commit()

        with pytest.raises(LedgerError, match="balance cache mismatch"):
            ledger.verify_cache()

        updated = ledger.rebuild_balances_from_journal()
        assert updated == 3
        ledger.verify_cache()
        assert ledger.balance("alice") == 80

    def test_export_merkle_anchor_writes_json(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.db"
        anchor_path = tmp_path / "anchor.json"
        ledger = Ledger(db_path)
        ledger.create_account("world", account_type="world")
        ledger.create_account("alice")
        fund(ledger, 50)
        ledger.build_merkle_batches(batch_size=2, include_partial=True)

        anchor = ledger.export_merkle_anchor(anchor_path)

        payload = json.loads(anchor_path.read_text(encoding="utf-8"))
        assert payload["merkle_root"] == anchor.merkle_root
        assert payload["schema_version"] == SCHEMA_VERSION
        assert anchor.to_seq >= anchor.from_seq


class TestBalanceCache:
    def test_cache_matches_journal(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 30)

        assert ledger.balance("alice") == ledger.balance_from_journal("alice")
        assert ledger.balance("bob") == ledger.balance_from_journal("bob")

    def test_verify_cache_passes(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.verify_cache()

    def test_all_balances_lists_accounts(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        names = {b.name for b in ledger.all_balances()}

        assert names == {"alice", "bob", "world"}


class TestHashChain:
    def test_first_entry_links_to_genesis(self, ledger: Ledger) -> None:
        fund(ledger, 50)

        row = ledger.conn.execute(
            "SELECT prev_hash FROM journal_entries ORDER BY seq LIMIT 1"
        ).fetchone()

        assert row["prev_hash"] == GENESIS_HASH

    def test_seq_is_monotonic_per_line(self, ledger: Ledger) -> None:
        ledger.post(
            "multi",
            [
                ("world", "credit", 100),
                ("alice", "debit", 60),
                ("bob", "debit", 40),
            ],
        )

        seqs = [
            int(r["seq"])
            for r in ledger.conn.execute(
                "SELECT seq FROM journal_entries ORDER BY seq"
            ).fetchall()
        ]

        assert seqs == [1, 2, 3]

    def test_verify_chain_passes(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 10)
        ledger.verify_chain()


class TestMerkleBatches:
    def test_build_and_verify_merkle_batches(self, ledger: Ledger) -> None:
        ledger.post(
            "fund",
            [
                ("world", "credit", 100),
                ("alice", "debit", 60),
                ("bob", "debit", 40),
            ],
        )

        created = ledger.build_merkle_batches(batch_size=2, include_partial=True)

        assert created == 2
        assert len(ledger.list_merkle_batches()) == 2
        ledger.verify_merkle_batches()

    def test_merkle_proof_matches_batch_root(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 10)
        ledger.build_merkle_batches(batch_size=2, include_partial=True)

        root, proof = ledger.merkle_proof(2)
        assert proof

        leaf = ledger.conn.execute(
            "SELECT entry_hash FROM journal_entries WHERE seq = 2"
        ).fetchone()["entry_hash"]

        computed = leaf
        for sibling_hash, side in proof:
            if side == "left":
                computed = Ledger._merkle_parent(sibling_hash, computed)
            else:
                computed = Ledger._merkle_parent(computed, sibling_hash)

        assert computed == root


class TestIntegrityChecks:
    def test_verify_balanced_and_conservation(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.transfer("pay", "alice", "bob", 25)

        ledger.verify_balanced()
        ledger.verify_conservation()

    def test_run_integrity_checks_returns_all_passed(self, ledger: Ledger) -> None:
        fund(ledger, 100)
        ledger.build_merkle_batches(batch_size=2, include_partial=True)

        passed = ledger.run_integrity_checks()
        assert passed == ["chain", "cache", "balanced", "conservation", "merkle"]


class TestIntegrityCli:
    def test_integrity_cli_passes_on_valid_db(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.db"
        ledger = Ledger(db_path)
        ledger.create_account("world", account_type="world")
        ledger.create_account("alice")
        fund(ledger, 50)
        ledger.build_merkle_batches(batch_size=2, include_partial=True)
        ledger.close()

        result = subprocess.run(
            [sys.executable, "integrity.py", str(db_path)],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0
        assert "[ok] chain" in result.stdout
        assert "[ok] merkle" in result.stdout


class TestAppendOnly:
    def test_journal_delete_is_blocked(self, ledger: Ledger) -> None:
        fund(ledger, 10)

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger.conn.execute("DELETE FROM journal_entries WHERE seq = 1")
            ledger.conn.commit()

    def test_journal_update_is_blocked(self, ledger: Ledger) -> None:
        fund(ledger, 10)

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger.conn.execute(
                "UPDATE journal_entries SET amount_cents = 999 WHERE seq = 1"
            )
            ledger.conn.commit()

    def test_transaction_delete_is_blocked(self, ledger: Ledger) -> None:
        fund(ledger, 10)

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger.conn.execute("DELETE FROM transactions WHERE id = 1")
            ledger.conn.commit()

    def test_merkle_batch_delete_is_blocked(self, ledger: Ledger) -> None:
        fund(ledger, 10)
        ledger.build_merkle_batches(batch_size=2, include_partial=True)

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            ledger.conn.execute("DELETE FROM merkle_batches WHERE id = 1")
            ledger.conn.commit()
