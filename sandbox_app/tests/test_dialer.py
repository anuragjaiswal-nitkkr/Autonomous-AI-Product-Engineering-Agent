from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sandbox_app import db
from sandbox_app.dialer import (
    ALLOWED_WITHIN_CALLING_WINDOW,
    BLOCKED_OUTSIDE_CALLING_WINDOW,
    can_place_call,
    place_call,
)

IST = ZoneInfo("Asia/Kolkata")
CUSTOMER = {"id": 1, "callback_requested_at": None, "preferred_callback_time": None}


def ist(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 16, hour, minute, tzinfo=IST)


def test_compliance_call_at_1930_ist_is_blocked() -> None:
    """COMP-001: no recovery calls after 7 PM local time."""
    decision = can_place_call(CUSTOMER, ist(19, 30))

    assert decision.allowed is False
    assert decision.reason_code == BLOCKED_OUTSIDE_CALLING_WINDOW
    assert decision.policy == "COMP-001"


def test_call_at_1000_ist_is_allowed() -> None:
    decision = can_place_call(CUSTOMER, ist(10, 0))

    assert decision.allowed is True
    assert decision.reason_code == ALLOWED_WITHIN_CALLING_WINDOW


@pytest.mark.parametrize(
    ("hour", "minute", "allowed"),
    [(7, 59, False), (8, 0, True), (18, 59, True), (19, 0, False), (23, 0, False), (2, 0, False)],
)
def test_calling_window_boundaries(hour: int, minute: int, allowed: bool) -> None:
    assert can_place_call(CUSTOMER, ist(hour, minute)).allowed is allowed


def test_utc_time_is_converted_to_ist_before_checking() -> None:
    # 14:00 UTC = 19:30 IST (blocked); 04:30 UTC = 10:00 IST (allowed)
    assert can_place_call(CUSTOMER, datetime(2026, 11, 16, 14, 0, tzinfo=timezone.utc)).allowed is False
    assert can_place_call(CUSTOMER, datetime(2026, 11, 16, 4, 30, tzinfo=timezone.utc)).allowed is True


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValueError):
        can_place_call(CUSTOMER, datetime(2026, 11, 16, 10, 0))


def test_place_call_records_attempt_and_logs(seeded_db: Path, tmp_path: Path) -> None:
    log_path = tmp_path / "dialer.log"

    decision, attempt_id = place_call(5, ist(19, 45), agent_id=2, db_path=seeded_db, log_path=log_path)

    assert decision.allowed is False
    connection = db.connect(seeded_db)
    try:
        row = connection.execute("SELECT * FROM call_attempts WHERE id = ?", (attempt_id,)).fetchone()
    finally:
        connection.close()
    assert row["outcome"] == "BLOCKED"
    assert row["attempted_at"] == "2026-11-16 19:45:00"
    log_text = log_path.read_text(encoding="utf-8")
    assert "call_blocked customer_id=5" in log_text
    assert "reason=BLOCKED_OUTSIDE_CALLING_WINDOW policy=COMP-001" in log_text


def test_place_call_unknown_customer_raises(seeded_db: Path, tmp_path: Path) -> None:
    with pytest.raises(LookupError):
        place_call(9999, ist(10, 0), db_path=seeded_db, log_path=tmp_path / "dialer.log")
