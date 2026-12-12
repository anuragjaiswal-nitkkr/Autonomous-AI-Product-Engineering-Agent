"""Collection dashboard: the headline numbers the operations team looks at every morning."""

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from sandbox_app import db
from sandbox_app.paths import DEFAULT_DB_PATH


@dataclass(frozen=True)
class CollectionSummary:
    date_from: date
    date_to: date
    total_collected: int        # rupees
    transaction_count: int
    paying_loans: int


def get_collection_summary(
    date_from: date, date_to: date, db_path: Path = DEFAULT_DB_PATH
) -> CollectionSummary:
    """Summarise collections between date_from and date_to (both inclusive, local dates)."""
    if date_to < date_from:
        raise ValueError("date_to must be on or after date_from")

    range_start = date_from.isoformat()
    range_end_exclusive = (date_to + timedelta(days=1)).isoformat()

    connection = db.connect(db_path)
    try:
        row = connection.execute(
            """
            SELECT COALESCE(SUM(amount), 0)  AS total_collected,
                   COUNT(*)                  AS transaction_count,
                   COUNT(DISTINCT loan_id)   AS paying_loans
            FROM transactions
            WHERE created_at >= ? AND created_at < ?
              AND status != 'PENDING'
            """,
            (range_start, range_end_exclusive),
        ).fetchone()
    finally:
        connection.close()

    return CollectionSummary(
        date_from=date_from,
        date_to=date_to,
        total_collected=int(row["total_collected"]),
        transaction_count=int(row["transaction_count"]),
        paying_loans=int(row["paying_loans"]),
    )
