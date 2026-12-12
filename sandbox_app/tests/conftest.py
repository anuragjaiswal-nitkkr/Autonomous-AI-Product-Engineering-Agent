"""Shared fixtures for the sandbox app's regression suite. Every test gets its own database."""

from pathlib import Path

import pytest

from sandbox_app import db
from sandbox_app.seed import seed_database


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    """A fresh database with the full deterministic seed data."""
    db_path = tmp_path / "seeded.db"
    seed_database(db_path)
    return db_path


@pytest.fixture
def small_db(tmp_path: Path) -> Path:
    """A database with one agent, one customer and one loan, and no transactions."""
    db_path = tmp_path / "small.db"
    connection = db.connect(db_path)
    try:
        db.recreate_schema(connection)
        with connection:
            connection.execute("INSERT INTO agents (id, name, team) VALUES (1, 'Test Agent', 'QA')")
            connection.execute(
                "INSERT INTO customers (id, name, phone, city) VALUES (1, 'Test Customer', '+919000000001', 'Pune')"
            )
            connection.execute(
                "INSERT INTO loans (id, customer_id, principal, outstanding, status, disbursed_on) "
                "VALUES (1, 1, 100000, 80000, 'ACTIVE', '2025-01-15')"
            )
    finally:
        connection.close()
    return db_path
