"""Finance reconciliation report, owned by the finance team.

Only money that actually settled (status SUCCESS) counts as collected. Reversed,
cancelled and pending transactions are listed separately so finance can reconcile
them against the bank statement.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from sandbox_app import db
from sandbox_app.paths import DEFAULT_DB_PATH

ALL_STATUSES: tuple[str, ...] = ("SUCCESS", "REVERSED", "CANCELLED", "PENDING")


@dataclass(frozen=True)
class StatusTotal:
    count: int
    amount: int  # rupees


@dataclass(frozen=True)
class FinanceReconciliation:
    date_from: date
    date_to: date
    net_collected: int                 # rupees, SUCCESS only
    by_status: dict[str, StatusTotal]


def get_reconciliation(
    date_from: date, date_to: date, db_path: Path = DEFAULT_DB_PATH
) -> FinanceReconciliation:
    """Break down transactions by status between date_from and date_to (both inclusive)."""
    if date_to < date_from:
        raise ValueError("date_to must be on or after date_from")

    range_start = date_from.isoformat()
    range_end_exclusive = (date_to + timedelta(days=1)).isoformat()

    connection = db.connect(db_path)
    try:
        rows = connection.execute(
            """
            SELECT status, COUNT(*) AS txn_count, COALESCE(SUM(amount), 0) AS amount
            FROM transactions
            WHERE created_at >= ? AND created_at < ?
            GROUP BY status
            """,
            (range_start, range_end_exclusive),
        ).fetchall()
    finally:
        connection.close()

    by_status = {status: StatusTotal(count=0, amount=0) for status in ALL_STATUSES}
    for row in rows:
        by_status[row["status"]] = StatusTotal(count=int(row["txn_count"]), amount=int(row["amount"]))

    return FinanceReconciliation(
        date_from=date_from,
        date_to=date_to,
        net_collected=by_status["SUCCESS"].amount,
        by_status=by_status,
    )
