from datetime import date
from pathlib import Path

from sandbox_app import db
from sandbox_app.reports import agent_performance, daily_collections, loan_portfolio_summary

NOV_1 = date(2026, 11, 1)
NOV_30 = date(2026, 11, 30)


def _success_total(db_path: Path) -> int:
    connection = db.connect(db_path)
    try:
        return connection.execute(
            "SELECT SUM(amount) FROM transactions WHERE status = 'SUCCESS' "
            "AND created_at >= '2026-11-01' AND created_at < '2026-12-01'"
        ).fetchone()[0]
    finally:
        connection.close()


def test_agent_performance_lists_every_agent(seeded_db: Path) -> None:
    rows = agent_performance(NOV_1, NOV_30, seeded_db)

    assert len(rows) == 5
    assert sum(row["amount_collected"] for row in rows) == _success_total(seeded_db)
    amounts = [row["amount_collected"] for row in rows]
    assert amounts == sorted(amounts, reverse=True)


def test_daily_collections_add_up(seeded_db: Path) -> None:
    rows = daily_collections(NOV_1, NOV_30, seeded_db)

    assert sum(row["amount_collected"] for row in rows) == _success_total(seeded_db)
    assert all("2026-11-01" <= row["day"] <= "2026-11-30" for row in rows)


def test_loan_portfolio_summary_covers_all_loans(seeded_db: Path) -> None:
    rows = loan_portfolio_summary(seeded_db)

    assert sum(row["loans"] for row in rows) == 60
