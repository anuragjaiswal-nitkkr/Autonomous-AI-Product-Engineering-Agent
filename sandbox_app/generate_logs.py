"""Regenerate the committed historical logs in sandbox_app/logs/ deterministically.

    python -m sandbox_app.generate_logs

The logs are built from the same seeded dataset as the database and use the app's own
log-line formatters, so they stay consistent with the code. Same input -> same bytes.
"""

import copy
import random
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sandbox_app import applog, notifications
from sandbox_app.config import load_config
from sandbox_app.dialer import CallDecision, build_decision_log_line
from sandbox_app.paths import LOG_DIR
from sandbox_app.seed import Dataset, build_dataset

LOG_SEED = 7
DIALER_VERSION = "3.4.1"
REMINDER_START = date(2026, 11, 10)
REMINDER_END = date(2026, 11, 30)
REMINDERS_PER_DAY = 4


def build_dialer_log_lines(dataset: Dataset, config: Mapping[str, Any]) -> list[str]:
    """One log line per call decision, plus completion lines and daily service lines."""
    rng = random.Random(LOG_SEED)
    dialer_config = config["dialer"]
    window = f"{dialer_config['calling_window_start_hour']:02d}:00-{dialer_config['calling_window_end_hour']:02d}:00"
    customers_by_id = {customer["id"]: customer for customer in dataset.customers}

    attempts_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for attempt in dataset.call_attempts:
        attempts_by_day[attempt["attempted_at"][:10]].append(attempt)

    entries: list[tuple[datetime, int, str]] = []  # (timestamp, order, line); order keeps ties stable
    for day_text in sorted(attempts_by_day):
        day_attempts = attempts_by_day[day_text]
        start = datetime.fromisoformat(f"{day_text} 07:00:00")
        entries.append((start, len(entries), applog.format_line(
            start, "INFO", "dialer", "service_started",
            {"version": DIALER_VERSION, "calling_window": window, "tz": dialer_config["timezone"]},
        )))
        entries.append((start, len(entries), applog.format_line(
            start, "INFO", "dialer", "queue_loaded", {"queue_size": len(day_attempts)},
        )))

        blocked = 0
        for attempt in day_attempts:
            when = datetime.fromisoformat(attempt["attempted_at"])
            customer = customers_by_id[attempt["customer_id"]]
            allowed = attempt["outcome"] != "BLOCKED"
            decision = CallDecision(allowed=allowed, reason_code=attempt["reason_code"])
            entries.append((when, len(entries), build_decision_log_line(
                customer, attempt["agent_id"], when, decision, attempt["id"],
            )))
            if not allowed:
                blocked += 1
                continue

            duration = rng.randint(35, 420) if attempt["outcome"] == "CONNECTED" else rng.randint(20, 45)
            ended = when + timedelta(seconds=duration)
            entries.append((ended, len(entries), applog.format_line(
                ended, "INFO", "dialer", "call_completed",
                {"customer_id": customer["id"], "attempt_id": attempt["id"],
                 "outcome": attempt["outcome"], "duration_s": duration},
            )))
            if attempt["outcome"] in ("NO_ANSWER", "BUSY") and rng.random() < 0.3:
                entries.append((ended, len(entries), applog.format_line(
                    ended, "WARN", "dialer", "retry_scheduled",
                    {"customer_id": customer["id"], "attempt_id": attempt["id"], "retry_in_min": 120},
                )))

        end = datetime.fromisoformat(f"{day_text} 23:59:00")
        entries.append((end, len(entries), applog.format_line(
            end, "INFO", "dialer", "daily_summary",
            {"attempts": len(day_attempts), "placed": len(day_attempts) - blocked, "blocked": blocked},
        )))

    entries.sort(key=lambda entry: (entry[0], entry[1]))
    return [line for _, _, line in entries]


def build_notification_log_lines(dataset: Dataset, config: Mapping[str, Any]) -> list[str]:
    """Daily WhatsApp reminder batches. Before the template expired the sends succeeded."""
    rng = random.Random(LOG_SEED + 1)
    local_tz = ZoneInfo(config["dialer"]["timezone"])
    template = config["notifications"]["default_template"]
    expired_on = date.fromisoformat(config["notifications"]["templates"][template]["expired_on"])

    # The configuration as it was while the template was still approved.
    historical_config = copy.deepcopy(dict(config))
    historical_config["notifications"]["templates"][template]["status"] = "APPROVED"

    active_customer_ids = sorted({loan["customer_id"] for loan in dataset.loans if loan["status"] == "ACTIVE"})
    customers_by_id = {customer["id"]: customer for customer in dataset.customers}

    lines: list[str] = []
    day = REMINDER_START
    while day <= REMINDER_END:
        config_for_day = historical_config if day < expired_on else config
        batch_start = datetime(day.year, day.month, day.day, 10, 0, 0)
        lines.append(applog.format_line(
            batch_start, "INFO", "notifications", "batch_started",
            {"channel": "whatsapp", "template": template, "recipients": REMINDERS_PER_DAY},
        ))

        sent = failed = 0
        for index, customer_id in enumerate(rng.sample(active_customer_ids, REMINDERS_PER_DAY)):
            send_time = batch_start + timedelta(seconds=5 + index * 7)
            result = notifications.send_payment_reminder(
                customers_by_id[customer_id],
                amount_due=rng.randrange(1_500, 12_001, 100),
                now=send_time.replace(tzinfo=local_tz),
                config=config_for_day,
                log_path=None,
            )
            lines.append(notifications.build_send_log_line(customers_by_id[customer_id], result, send_time))
            if result.success:
                sent += 1
            else:
                failed += 1

        batch_end = batch_start + timedelta(minutes=1)
        lines.append(applog.format_line(
            batch_end, "WARN" if failed else "INFO", "notifications", "batch_finished",
            {"sent": sent, "failed": failed},
        ))
        day += timedelta(days=1)
    return lines


def write_logs(log_dir: Path = LOG_DIR) -> dict[str, int]:
    """Write dialer.log and notifications.log into log_dir. Returns line counts."""
    config = load_config()
    dataset = build_dataset(config=config)
    outputs = {
        "dialer.log": build_dialer_log_lines(dataset, config),
        "notifications.log": build_notification_log_lines(dataset, config),
    }
    log_dir.mkdir(parents=True, exist_ok=True)
    for file_name, lines in outputs.items():
        (log_dir / file_name).write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return {file_name: len(lines) for file_name, lines in outputs.items()}


if __name__ == "__main__":
    print(write_logs())
