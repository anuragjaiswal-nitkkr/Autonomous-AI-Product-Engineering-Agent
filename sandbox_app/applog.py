"""Tiny helper that formats and appends application log lines.

Format (one event per line, key=value fields so lines are easy to grep):
    2026-11-12 20:31:07 WARN  [dialer] call_blocked customer_id=14 reason=...
"""

from datetime import datetime
from pathlib import Path
from typing import Any


def format_line(
    timestamp: datetime, level: str, component: str, event: str, fields: dict[str, Any]
) -> str:
    """Build one log line. Timestamps are written in the local (IST) time they were given."""
    field_text = " ".join(f"{key}={value}" for key, value in fields.items())
    return f"{timestamp:%Y-%m-%d %H:%M:%S} {level:<5} [{component}] {event} {field_text}".rstrip()


def append_line(log_path: Path, line: str) -> None:
    """Append a single line to a log file, creating the folder if needed."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
