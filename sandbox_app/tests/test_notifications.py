from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sandbox_app.notifications import WA_TEMPLATE_NOT_FOUND, send_payment_reminder

IST = ZoneInfo("Asia/Kolkata")
CUSTOMER = {"id": 7, "name": "Test Customer", "phone": "+919000000007"}
NOW = datetime(2026, 11, 2, 10, 0, tzinfo=IST)


def test_reminder_with_approved_template_is_sent(tmp_path: Path) -> None:
    result = send_payment_reminder(
        CUSTOMER, 2500, NOW, template_name="payment_reminder_v1", log_path=tmp_path / "n.log"
    )

    assert result.success is True
    assert result.message_id is not None and result.message_id.startswith("wamid.")


def test_message_id_is_deterministic() -> None:
    first = send_payment_reminder(CUSTOMER, 2500, NOW, template_name="payment_reminder_v1", log_path=None)
    second = send_payment_reminder(CUSTOMER, 2500, NOW, template_name="payment_reminder_v1", log_path=None)

    assert first.message_id == second.message_id


def test_unknown_template_fails(tmp_path: Path) -> None:
    result = send_payment_reminder(CUSTOMER, 2500, NOW, template_name="does_not_exist", log_path=None)

    assert result.success is False
    assert result.error_code == WA_TEMPLATE_NOT_FOUND


def test_send_is_logged(tmp_path: Path) -> None:
    log_path = tmp_path / "notifications.log"

    send_payment_reminder(CUSTOMER, 2500, NOW, template_name="payment_reminder_v1", log_path=log_path)

    assert "whatsapp_sent customer_id=7 template=payment_reminder_v1" in log_path.read_text(encoding="utf-8")


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValueError):
        send_payment_reminder(CUSTOMER, 2500, datetime(2026, 11, 2, 10, 0), log_path=None)
