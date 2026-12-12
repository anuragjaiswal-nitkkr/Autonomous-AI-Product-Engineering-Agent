"""Deterministic seed data for the sandbox database.

`build_dataset()` creates all rows in memory using a fixed random seed, so every run
produces exactly the same data (the evaluation suite depends on stable numbers).
`seed_database()` drops and recreates every table, then inserts that data, so it is
idempotent: running it twice leaves the same database.
"""

import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sandbox_app import db
from sandbox_app.config import load_config
from sandbox_app.dialer import can_place_call
from sandbox_app.paths import DEFAULT_DB_PATH

SEED = 20261101

NUM_CUSTOMERS = 50
NUM_EXTRA_LOANS = 10  # some customers hold a second loan
NUM_TRANSACTIONS = 300

TRANSACTION_START = date(2026, 10, 1)
TRANSACTION_DAYS = 61  # 1 Oct 2026 .. 30 Nov 2026
CALL_START = date(2026, 11, 1)
CALL_DAYS = 30  # 1 Nov 2026 .. 30 Nov 2026

TRANSACTION_STATUS_WEIGHTS: dict[str, int] = {
    "SUCCESS": 76,
    "PENDING": 8,
    "REVERSED": 9,
    "CANCELLED": 7,
}
LOAN_STATUS_WEIGHTS: dict[str, int] = {"ACTIVE": 80, "SETTLED": 12, "CLOSED": 8}
CALL_OUTCOME_WEIGHTS: dict[str, int] = {"CONNECTED": 35, "NO_ANSWER": 40, "BUSY": 10, "SWITCHED_OFF": 15}

# Hour-of-day an agent tries a call (most inside business hours, a few early or late).
CALL_HOUR_WEIGHTS: dict[int, int] = {
    7: 2, 8: 8, 9: 10, 10: 12, 11: 12, 12: 9, 13: 7, 14: 10,
    15: 11, 16: 11, 17: 10, 18: 8, 19: 4, 20: 3, 21: 2,
}

AGENTS: tuple[tuple[int, str, str], ...] = (
    (1, "Priya Sharma", "North"),
    (2, "Rahul Verma", "North"),
    (3, "Sneha Iyer", "South"),
    (4, "Arjun Nair", "South"),
    (5, "Kavita Joshi", "West"),
)

FIRST_NAMES: tuple[str, ...] = (
    "Aarav", "Vivaan", "Aditya", "Vihaan", "Arjun", "Sai", "Reyansh", "Ayaan", "Krishna", "Ishaan",
    "Ananya", "Diya", "Aadhya", "Saanvi", "Pari", "Myra", "Anika", "Navya", "Kiara", "Meera",
)
LAST_NAMES: tuple[str, ...] = (
    "Patel", "Singh", "Kumar", "Gupta", "Reddy", "Rao", "Das", "Mehta", "Shah", "Pillai",
    "Chopra", "Bose", "Mishra", "Yadav", "Kulkarni",
)
CITIES: tuple[str, ...] = (
    "Mumbai", "Delhi", "Bengaluru", "Hyderabad", "Chennai", "Pune", "Kolkata", "Jaipur", "Lucknow",
)

# Borrowers who asked to be called back in the evening: customer_id -> (requested_at, preferred time).
CALLBACK_REQUESTS: dict[int, tuple[str, str]] = {
    4: ("2026-11-03 11:20:00", "20:30"),
    11: ("2026-11-05 16:45:00", "19:30"),
    17: ("2026-11-08 12:10:00", "20:00"),
    23: ("2026-11-10 10:05:00", "21:00"),
    32: ("2026-11-12 15:30:00", "20:30"),
    45: ("2026-11-15 13:40:00", "19:45"),
}


@dataclass
class Dataset:
    agents: list[dict[str, Any]] = field(default_factory=list)
    customers: list[dict[str, Any]] = field(default_factory=list)
    loans: list[dict[str, Any]] = field(default_factory=list)
    transactions: list[dict[str, Any]] = field(default_factory=list)
    call_attempts: list[dict[str, Any]] = field(default_factory=list)


def build_dataset(seed: int = SEED, config: Mapping[str, Any] | None = None) -> Dataset:
    """Build every row in memory. Same seed -> same rows, every time."""
    loaded_config = config if config is not None else load_config()
    rng = random.Random(seed)
    dataset = Dataset()
    dataset.agents = [{"id": a_id, "name": name, "team": team} for a_id, name, team in AGENTS]
    dataset.customers = _build_customers(rng)
    dataset.loans = _build_loans(rng)
    dataset.transactions = _build_transactions(rng, dataset.loans)
    dataset.call_attempts = _build_call_attempts(rng, dataset.customers, loaded_config)
    return dataset


def seed_database(db_path: Path = DEFAULT_DB_PATH, seed: int = SEED) -> dict[str, int]:
    """(Re)create the database at db_path with the deterministic dataset. Returns row counts."""
    dataset = build_dataset(seed)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    connection = db.connect(db_path)
    try:
        db.recreate_schema(connection)
        with connection:
            _insert_rows(connection, "agents", dataset.agents)
            _insert_rows(connection, "customers", dataset.customers)
            _insert_rows(connection, "loans", dataset.loans)
            _insert_rows(connection, "transactions", dataset.transactions)
            _insert_rows(connection, "call_attempts", dataset.call_attempts)
    finally:
        connection.close()

    return {
        "agents": len(dataset.agents),
        "customers": len(dataset.customers),
        "loans": len(dataset.loans),
        "transactions": len(dataset.transactions),
        "call_attempts": len(dataset.call_attempts),
    }


def _insert_rows(connection: Any, table: str, rows: list[dict[str, Any]]) -> None:
    """Insert a list of same-shaped dicts into `table`."""
    if not rows:
        return
    columns = list(rows[0].keys())
    placeholders = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
    connection.executemany(sql, [tuple(row[col] for col in columns) for row in rows])


def _weighted_choice(rng: random.Random, weights: Mapping[Any, int]) -> Any:
    return rng.choices(list(weights.keys()), weights=list(weights.values()))[0]


def _build_customers(rng: random.Random) -> list[dict[str, Any]]:
    customers = []
    for customer_id in range(1, NUM_CUSTOMERS + 1):
        requested_at, preferred_time = CALLBACK_REQUESTS.get(customer_id, (None, None))
        customers.append(
            {
                "id": customer_id,
                "name": f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}",
                "phone": f"+91{rng.randint(7000000000, 9999999999)}",
                "city": rng.choice(CITIES),
                "callback_requested_at": requested_at,
                "preferred_callback_time": preferred_time,
            }
        )
    return customers


def _build_loans(rng: random.Random) -> list[dict[str, Any]]:
    # Loan i belongs to customer i for the first NUM_CUSTOMERS loans, then a few extra loans.
    owners = list(range(1, NUM_CUSTOMERS + 1))
    owners += [rng.randint(1, NUM_CUSTOMERS) for _ in range(NUM_EXTRA_LOANS)]

    loans = []
    for loan_id, customer_id in enumerate(owners, start=1):
        principal = rng.randrange(20_000, 300_001, 5_000)
        status = _weighted_choice(rng, LOAN_STATUS_WEIGHTS)
        if status == "ACTIVE":
            outstanding = round(principal * rng.uniform(0.35, 1.15), -1)  # nearest 10 rupees
        else:
            outstanding = 0
        disbursed_on = date(2024, 1, 1) + timedelta(days=rng.randint(0, 600))
        loans.append(
            {
                "id": loan_id,
                "customer_id": customer_id,
                "principal": principal,
                "outstanding": int(outstanding),
                "status": status,
                "disbursed_on": disbursed_on.isoformat(),
            }
        )
    return loans


def _build_transactions(rng: random.Random, loans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unsorted = []
    for _ in range(NUM_TRANSACTIONS):
        loan = rng.choice(loans)
        day = TRANSACTION_START + timedelta(days=rng.randrange(TRANSACTION_DAYS))
        created_at = datetime(
            day.year, day.month, day.day, rng.randint(9, 20), rng.randint(0, 59), rng.randint(0, 59)
        )
        unsorted.append(
            {
                "loan_id": loan["id"],
                "agent_id": rng.randint(1, len(AGENTS)),
                "amount": rng.randrange(500, 15_001, 50),
                "status": _weighted_choice(rng, TRANSACTION_STATUS_WEIGHTS),
                "created_at": f"{created_at:%Y-%m-%d %H:%M:%S}",
            }
        )
    unsorted.sort(key=lambda txn: txn["created_at"])
    return [{"id": txn_id, **txn} for txn_id, txn in enumerate(unsorted, start=1)]


def _build_call_attempts(
    rng: random.Random, customers: list[dict[str, Any]], config: Mapping[str, Any]
) -> list[dict[str, Any]]:
    local_tz = ZoneInfo(config["dialer"]["timezone"])
    planned: list[tuple[datetime, dict[str, Any], int]] = []

    # Normal daily calling.
    for day_offset in range(CALL_DAYS):
        day = CALL_START + timedelta(days=day_offset)
        for _ in range(rng.randint(5, 8)):
            hour = _weighted_choice(rng, CALL_HOUR_WEIGHTS)
            when = datetime(day.year, day.month, day.day, hour, rng.randint(0, 59), rng.randint(0, 59))
            planned.append((when, rng.choice(customers), rng.randint(1, len(AGENTS))))

    # Agents trying to honour evening callback requests at the time the borrower asked for.
    customers_by_id = {customer["id"]: customer for customer in customers}
    for customer_id, (requested_at, preferred_time) in CALLBACK_REQUESTS.items():
        first_day = datetime.fromisoformat(requested_at).date()
        hour_text, minute_text = preferred_time.split(":")
        for _ in range(3):
            day = first_day + timedelta(days=rng.randint(0, 12))
            when = datetime(day.year, day.month, day.day, int(hour_text), int(minute_text), rng.randint(0, 59))
            when += timedelta(minutes=rng.randint(-3, 8))
            planned.append((when, customers_by_id[customer_id], rng.randint(1, len(AGENTS))))

    planned.sort(key=lambda item: (item[0], item[1]["id"]))

    attempts = []
    for attempt_id, (when, customer, agent_id) in enumerate(planned, start=1):
        decision = can_place_call(customer, when.replace(tzinfo=local_tz), config)
        outcome = _weighted_choice(rng, CALL_OUTCOME_WEIGHTS) if decision.allowed else "BLOCKED"
        attempts.append(
            {
                "id": attempt_id,
                "customer_id": customer["id"],
                "agent_id": agent_id,
                "attempted_at": f"{when:%Y-%m-%d %H:%M:%S}",
                "outcome": outcome,
                "reason_code": decision.reason_code,
            }
        )
    return attempts
