"""The committed logs are reproducible, and every CLI command runs end to end."""

import subprocess
import sys
from pathlib import Path

from sandbox_app.generate_logs import write_logs
from sandbox_app.paths import LOG_DIR, PROJECT_ROOT


def test_committed_logs_match_regenerated_logs(tmp_path: Path) -> None:
    write_logs(tmp_path)
    for name in ("dialer.log", "notifications.log"):
        committed = (LOG_DIR / name).read_text(encoding="utf-8").splitlines()
        regenerated = (tmp_path / name).read_text(encoding="utf-8").splitlines()
        assert committed == regenerated, f"{name} is stale: run python -m sandbox_app.generate_logs"


def _cli(tmp_path: Path, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "sandbox_app", "--db", str(tmp_path / "cli.db"),
         "--log-dir", str(tmp_path / "logs"), *args],
        cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_every_cli_command_runs(tmp_path: Path) -> None:
    assert "transactions   300" in _cli(tmp_path, "seed")
    assert "Total collected : Rs 1,065,050" in _cli(tmp_path, "dashboard", "--from", "2026-11-01", "--to", "2026-11-30")
    assert "Net collected (SUCCESS) : Rs 862,950" in _cli(tmp_path, "finance", "--from", "2026-11-01", "--to", "2026-11-30")
    assert "BLOCKED" in _cli(tmp_path, "call", "--customer", "4", "--at", "2026-12-10T19:30")
    assert "ALLOWED" in _cli(tmp_path, "call", "--customer", "4", "--at", "2026-12-10T10:00")
    assert "Rs 60,000.00" in _cli(tmp_path, "settle", "--principal", "100000", "--outstanding", "100000",
                                  "--campaign", "DIWALI50")
    assert "WA_TEMPLATE_NOT_APPROVED" in _cli(tmp_path, "notify", "--customer", "7", "--at", "2026-12-10T10:00")

    dialer_log = (tmp_path / "logs" / "dialer.log").read_text(encoding="utf-8")
    assert "call_blocked customer_id=4" in dialer_log


def test_cli_unknown_customer_exits_non_zero(tmp_path: Path) -> None:
    _cli(tmp_path, "seed")
    result = subprocess.run(
        [sys.executable, "-m", "sandbox_app", "--db", str(tmp_path / "cli.db"),
         "--log-dir", str(tmp_path / "logs"), "call", "--customer", "9999", "--at", "2026-12-10T10:00"],
        cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 2
