"""WhatsApp payment reminders.

There is no network access: `_simulated_whatsapp_send` stands in for the WhatsApp
Business API provider and applies the same template rule the real provider does
(only APPROVED templates may be sent).
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sandbox_app import applog
from sandbox_app.config import load_config
from sandbox_app.paths import RUNTIME_LOG_DIR

WA_TEMPLATE_NOT_FOUND = "WA_TEMPLATE_NOT_FOUND"
WA_TEMPLATE_NOT_APPROVED = "WA_TEMPLATE_NOT_APPROVED"

DEFAULT_NOTIFICATIONS_LOG_PATH: Path = RUNTIME_LOG_DIR / "notifications.log"


@dataclass(frozen=True)
class SendResult:
    success: bool
    template: str
    message_id: str | None = None
    error_code: str | None = None
    template_status: str | None = None


def send_payment_reminder(
    customer: Mapping[str, Any],
    amount_due: int,
    now: datetime,
    template_name: str | None = None,
    config: Mapping[str, Any] | None = None,
    log_path: Path | None = DEFAULT_NOTIFICATIONS_LOG_PATH,
) -> SendResult:
    """Send a payment reminder for `amount_due` rupees and log the outcome.

    Pass log_path=None to skip writing a log line.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    loaded_config = config if config is not None else load_config()
    notification_config = loaded_config["notifications"]
    template = template_name or notification_config["default_template"]

    result = _simulated_whatsapp_send(
        phone=customer["phone"],
        template=template,
        params={"name": customer["name"], "amount_due": amount_due},
        templates=notification_config["templates"],
        now=now,
    )

    if log_path is not None:
        local_now = now.astimezone(ZoneInfo(loaded_config["dialer"]["timezone"]))
        applog.append_line(log_path, build_send_log_line(customer, result, local_now))
    return result


def build_send_log_line(customer: Mapping[str, Any], result: SendResult, local_time: datetime) -> str:
    """Format the log line written after a send attempt."""
    fields: dict[str, Any] = {"customer_id": customer["id"], "template": result.template}
    if result.success:
        fields["message_id"] = result.message_id
        return applog.format_line(local_time, "INFO", "notifications", "whatsapp_sent", fields)
    fields["error"] = result.error_code
    if result.template_status is not None:
        fields["template_status"] = result.template_status
    return applog.format_line(local_time, "ERROR", "notifications", "whatsapp_failed", fields)


def _simulated_whatsapp_send(
    phone: str,
    template: str,
    params: Mapping[str, Any],
    templates: Mapping[str, Mapping[str, Any]],
    now: datetime,
) -> SendResult:
    """Pretend to call the WhatsApp provider. Deterministic: same inputs give the same message id."""
    if template not in templates:
        return SendResult(success=False, template=template, error_code=WA_TEMPLATE_NOT_FOUND)

    status = templates[template]["status"]
    if status != "APPROVED":
        return SendResult(
            success=False,
            template=template,
            error_code=WA_TEMPLATE_NOT_APPROVED,
            template_status=status,
        )

    fingerprint = f"{phone}|{template}|{sorted(params.items())}|{now.isoformat()}"
    message_id = "wamid." + hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:16]
    return SendResult(success=True, template=template, message_id=message_id, template_status=status)
