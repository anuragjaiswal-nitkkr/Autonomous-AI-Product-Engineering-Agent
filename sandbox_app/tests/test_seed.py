from pathlib import Path

from sandbox_app import db
from sandbox_app.seed import build_dataset, seed_database


def _fingerprint(db_path: Path) -> tuple:
    connection = db.connect(db_path)
    try:
        return (
            connection.execute("SELECT COUNT(*), SUM(amount) FROM transactions").fetchone()[:],
            connection.execute("SELECT COUNT(*) FROM customers").fetchone()[0],
            connection.execute("SELECT COUNT(*) FROM call_attempts").fetchone()[0],
            connection.execute("SELECT group_concat(name) FROM customers").fetchone()[0],
        )
    finally:
        connection.close()


def test_seed_creates_expected_row_counts(tmp_path: Path) -> None:
    counts = seed_database(tmp_path / "a.db")

    assert counts["customers"] == 50
    assert counts["transactions"] == 300
    assert counts["agents"] == 5


def test_seed_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "a.db"
    seed_database(db_path)
    first = _fingerprint(db_path)
    seed_database(db_path)

    assert _fingerprint(db_path) == first


def test_dataset_is_deterministic() -> None:
    assert build_dataset() == build_dataset()


def test_all_transaction_statuses_are_present() -> None:
    statuses = {txn["status"] for txn in build_dataset().transactions}

    assert statuses == {"SUCCESS", "REVERSED", "CANCELLED", "PENDING"}
