"""Management reports shown on screen to team leads."""

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sandbox_app import db
from sandbox_app.paths import DEFAULT_DB_PATH


def agent_performance(
    date_from: date, date_to: date, db_path: Path = DEFAULT_DB_PATH
) -> list[dict[str, Any]]:
    """Successful collections per agent in the date range (inclusive), best first."""
    connection = db.connect(db_path)
    try:
        rows = connection.execute(
            """
            SELECT a.id AS agent_id, a.name AS agent_name, a.team AS team,
                   COUNT(t.id) AS successful_payments,
                   COALESCE(SUM(t.amount), 0) AS amount_collected
            FROM agents a
            LEFT JOIN transactions t
                   ON t.agent_id = a.id
                  AND t.status = 'SUCCESS'
                  AND t.created_at >= ? AND t.created_at < ?
            GROUP BY a.id
            ORDER BY amount_collected DESC, a.id
            """,
            (date_from.isoformat(), (date_to + timedelta(days=1)).isoformat()),
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def daily_collections(
    date_from: date, date_to: date, db_path: Path = DEFAULT_DB_PATH
) -> list[dict[str, Any]]:
    """Successful collections per day in the date range (inclusive)."""
    connection = db.connect(db_path)
    try:
        rows = connection.execute(
            """
            SELECT substr(created_at, 1, 10) AS day,
                   COUNT(*) AS successful_payments,
                   SUM(amount) AS amount_collected
            FROM transactions
            WHERE status = 'SUCCESS' AND created_at >= ? AND created_at < ?
            GROUP BY day
            ORDER BY day
            """,
            (date_from.isoformat(), (date_to + timedelta(days=1)).isoformat()),
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]


def loan_portfolio_summary(db_path: Path = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    """Number of loans and total outstanding per loan status."""
    connection = db.connect(db_path)
    try:
        rows = connection.execute(
            """
            SELECT status, COUNT(*) AS loans, SUM(outstanding) AS total_outstanding
            FROM loans
            GROUP BY status
            ORDER BY status
            """
        ).fetchall()
    finally:
        connection.close()
    return [dict(row) for row in rows]
