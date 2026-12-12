"""Outbound dialer: decides whether a collection call may be placed right now.

The clock is always passed in (`now`), never read inside this module, so the
decision is fully testable for any date and time.

Policy reference: COMP-001 Calling Hours (sandbox_app/docs/policies/COMP-001_calling_hours.md).
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sandbox_app import applog, db
from sandbox_app.config import load_config
from sandbox_app.paths import DEFAULT_DB_PATH, RUNTIME_LOG_DIR

POLICY_ID = "COMP-001"

ALLOWED_WITHIN_CALLING_WINDOW = "ALLOWED_WITHIN_CALLING_WINDOW"
ALLOWED_BORROWER_REQUESTED_CALLBACK = "ALLOWED_BORROWER_REQUESTED_CALLBACK"
BLOCKED_OUTSIDE_CALLING_WINDOW = "BLOCKED_OUTSIDE_CALLING_WINDOW"

# COMP-001 v2: from this date a call outside the window is permitted if the
# borrower specifically requested it (only when enabled in config).
BORROWER_CALLBACK_EXCEPTION_EFFECTIVE_FROM = date(2027, 1, 1)

# How far a call may be from the borrower's requested time and still count as "the call they asked for".
CALLBACK_TOLERANCE = timedelta(minutes=30)

DEFAULT_DIALER_LOG_PATH: Path = RUNTIME_LOG_DIR / "dialer.log"


@dataclass(frozen=True)
class CallDecision:
    allowed: bool
    reason_code: str
    policy: str = POLICY_ID


def can_place_call(
    customer: Mapping[str, Any],
    now: datetime,
    config: Mapping[str, Any] | None = None,
) -> CallDecision:
    """Return whether calling `customer` at instant `now` is allowed, and why.

    `now` must be timezone-aware; it is converted to the configured local timezone
    before comparing against the calling window.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware (e.g. datetime(..., tzinfo=ZoneInfo('Asia/Kolkata')))")

    dialer_config = (config if config is not None else load_config())["dialer"]
    local_tz = ZoneInfo(dialer_config["timezone"])
    local_now = now.astimezone(local_tz)

    start_hour: int = dialer_config["calling_window_start_hour"]
    end_hour: int = dialer_config["calling_window_end_hour"]

    if start_hour <= local_now.hour < end_hour:
        return CallDecision(allowed=True, reason_code=ALLOWED_WITHIN_CALLING_WINDOW)

    if _is_borrower_requested_callback(customer, local_now, dialer_config):
        return CallDecision(allowed=True, reason_code=ALLOWED_BORROWER_REQUESTED_CALLBACK)

    return CallDecision(allowed=False, reason_code=BLOCKED_OUTSIDE_CALLING_WINDOW)


def _is_borrower_requested_callback(
    customer: Mapping[str, Any], local_now: datetime, dialer_config: Mapping[str, Any]
) -> bool:
    """True only if the COMP-001 v2 borrower-request exception applies to this exact call."""
    if not dialer_config.get("allow_borrower_requested_callbacks", False):
        return False
    if local_now.date() < BORROWER_CALLBACK_EXCEPTION_EFFECTIVE_FROM:
        return False

    requested_at_text = customer.get("callback_requested_at")
    preferred_time_text = customer.get("preferred_callback_time")
    if not requested_at_text or not preferred_time_text:
        return False

    # Stored timestamps are local time without an offset; attach the local timezone.
    requested_at = datetime.fromisoformat(requested_at_text).replace(tzinfo=local_now.tzinfo)
    if requested_at > local_now:
        return False  # the request must exist before the call is made

    hour_text, minute_text = preferred_time_text.split(":")
    preferred_today = local_now.replace(
        hour=int(hour_text), minute=int(minute_text), second=0, microsecond=0
    )
    return abs(local_now - preferred_today) <= CALLBACK_TOLERANCE


def build_decision_log_line(
    customer: Mapping[str, Any],
    agent_id: int,
    local_time: datetime,
    decision: CallDecision,
    attempt_id: int,
) -> str:
    """Format the log line the dialer writes for a call decision."""
    fields: dict[str, Any] = {"customer_id": customer["id"], "agent_id": agent_id, "attempt_id": attempt_id}
    if decision.allowed:
        fields["reason"] = decision.reason_code
        return applog.format_line(local_time, "INFO", "dialer", "call_placed", fields)

    fields["reason"] = decision.reason_code
    fields["policy"] = decision.policy
    fields["local_time"] = f"{local_time:%H:%M}"
    if customer.get("callback_requested_at"):
        fields["callback_requested"] = "true"
        fields["preferred_callback_time"] = customer.get("preferred_callback_time")
    return applog.format_line(local_time, "WARN", "dialer", "call_blocked", fields)


def place_call(
    customer_id: int,
    now: datetime,
    agent_id: int = 1,
    db_path: Path = DEFAULT_DB_PATH,
    config: Mapping[str, Any] | None = None,
    log_path: Path = DEFAULT_DIALER_LOG_PATH,
) -> tuple[CallDecision, int]:
    """Decide, record the attempt in call_attempts, and write a dialer log line.

    Returns (decision, attempt_id). Raises LookupError for an unknown customer.
    """
    loaded_config = config if config is not None else load_config()
    local_now = now.astimezone(ZoneInfo(loaded_config["dialer"]["timezone"]))

    connection = db.connect(db_path)
    try:
        customer = db.get_customer(connection, customer_id)
        if customer is None:
            raise LookupError(f"customer {customer_id} not found")

        decision = can_place_call(customer, now, loaded_config)
        outcome = "DIALED" if decision.allowed else "BLOCKED"
        with connection:
            cursor = connection.execute(
                "INSERT INTO call_attempts (customer_id, agent_id, attempted_at, outcome, reason_code) "
                "VALUES (?, ?, ?, ?, ?)",
                (customer_id, agent_id, f"{local_now:%Y-%m-%d %H:%M:%S}", outcome, decision.reason_code),
            )
        attempt_id = int(cursor.lastrowid)
    finally:
        connection.close()

    line = build_decision_log_line(customer, agent_id, local_now, decision, attempt_id)
    applog.append_line(log_path, line)
    return decision, attempt_id
