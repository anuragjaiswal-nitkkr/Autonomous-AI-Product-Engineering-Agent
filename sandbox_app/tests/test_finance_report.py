from datetime import date
from pathlib import Path

from sandbox_app import db
from sandbox_app.finance_report import ALL_STATUSES, get_reconciliation
from sandbox_app.tests.helpers import add_transaction


def test_net_collected_counts_only_success(small_db: Path) -> None:
    add_transaction(small_db, 1000, "SUCCESS", "2026-11-02 10:00:00")
    add_transaction(small_db, 400, "REVERSED", "2026-11-02 11:00:00")
    add_transaction(small_db, 300, "CANCELLED", "2026-11-02 12:00:00")
    add_transaction(small_db, 200, "PENDING", "2026-11-02 13:00:00")

    report = get_reconciliation(date(2026, 11, 1), date(2026, 11, 30), small_db)

    assert report.net_collected == 1000
    assert report.by_status["REVERSED"].amount == 400
    assert report.by_status["CANCELLED"].amount == 300
    assert report.by_status["PENDING"].amount == 200


def test_every_status_is_reported_even_when_empty(small_db: Path) -> None:
    report = get_reconciliation(date(2026, 11, 1), date(2026, 11, 30), small_db)

    assert set(report.by_status) == set(ALL_STATUSES)
    assert report.net_collected == 0


def test_reconciliation_matches_raw_sql_on_seed_data(seeded_db: Path) -> None:
    report = get_reconciliation(date(2026, 11, 1), date(2026, 11, 30), seeded_db)

    connection = db.connect(seeded_db)
    try:
        expected = connection.execute(
            "SELECT SUM(amount) FROM transactions WHERE status = 'SUCCESS' "
            "AND created_at >= '2026-11-01' AND created_at < '2026-12-01'"
        ).fetchone()[0]
    finally:
        connection.close()

    assert report.net_collected == expected
