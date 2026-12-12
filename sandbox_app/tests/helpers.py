"""Test helpers for the sandbox app's regression suite."""

from pathlib import Path

from sandbox_app import db


def add_transaction(db_path: Path, amount: int, status: str, created_at: str) -> None:
    """Insert one transaction for loan 1 / agent 1."""
    connection = db.connect(db_path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO transactions (loan_id, agent_id, amount, status, created_at) VALUES (1, 1, ?, ?, ?)",
                (amount, status, created_at),
            )
    finally:
        connection.close()
