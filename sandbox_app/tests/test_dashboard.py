from datetime import date
from pathlib import Path

import pytest

from sandbox_app.dashboard import get_collection_summary
from sandbox_app.tests.helpers import add_transaction


def test_collection_summary_sums_payments(small_db: Path) -> None:
    add_transaction(small_db, 1000, "SUCCESS", "2026-11-02 10:15:00")
    add_transaction(small_db, 2500, "SUCCESS", "2026-11-03 14:40:00")

    summary = get_collection_summary(date(2026, 11, 1), date(2026, 11, 30), small_db)

    assert summary.total_collected == 3500
    assert summary.transaction_count == 2
    assert summary.paying_loans == 1


def test_pending_payments_are_not_counted(small_db: Path) -> None:
    add_transaction(small_db, 1000, "SUCCESS", "2026-11-02 10:15:00")
    add_transaction(small_db, 700, "PENDING", "2026-11-03 11:00:00")

    summary = get_collection_summary(date(2026, 11, 1), date(2026, 11, 30), small_db)

    assert summary.total_collected == 1000


def test_date_range_is_inclusive_of_both_ends(small_db: Path) -> None:
    add_transaction(small_db, 100, "SUCCESS", "2026-10-31 23:59:59")  # before range
    add_transaction(small_db, 200, "SUCCESS", "2026-11-01 00:00:00")  # first day
    add_transaction(small_db, 300, "SUCCESS", "2026-11-30 23:59:59")  # last day
    add_transaction(small_db, 400, "SUCCESS", "2026-12-01 00:00:00")  # after range

    summary = get_collection_summary(date(2026, 11, 1), date(2026, 11, 30), small_db)

    assert summary.total_collected == 500


def test_invalid_range_raises(small_db: Path) -> None:
    with pytest.raises(ValueError):
        get_collection_summary(date(2026, 11, 30), date(2026, 11, 1), small_db)
