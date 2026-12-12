"""Proof that every planted sandbox scenario is real and reproducible.

Ground truth for each scenario is documented in docs/sandbox_scenarios.md.
Every test uses its own temporary database (tmp_path); none touches runtime/sandbox.db,
and sandbox_app/ itself is never modified (Scenario 5 works on a temporary copy).
"""

import inspect
import os
import shutil
import subprocess
import sys
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sandbox_app import db, notifications, reports
from sandbox_app.__main__ import build_parser
from sandbox_app.config import load_config
from sandbox_app.dashboard import get_collection_summary
from sandbox_app.dialer import (
    ALLOWED_BORROWER_REQUESTED_CALLBACK,
    BLOCKED_OUTSIDE_CALLING_WINDOW,
    can_place_call,
)
from sandbox_app.finance_report import get_reconciliation
from sandbox_app.paths import LOG_DIR, PACKAGE_DIR
from sandbox_app.pricing import compute_settlement_amount
from sandbox_app.seed import seed_database

IST = ZoneInfo("Asia/Kolkata")
NOV_1 = date(2026, 11, 1)
NOV_30 = date(2026, 11, 30)


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "scenario.db"
    seed_database(db_path)
    return db_path


# --------------------------------------------------------------------------- Scenario 1
class TestScenario1DashboardMismatch:
    def test_dashboard_and_finance_totals_differ(self, seeded_db: Path) -> None:
        dashboard_total = get_collection_summary(NOV_1, NOV_30, seeded_db).total_collected
        finance_total = get_reconciliation(NOV_1, NOV_30, seeded_db).net_collected

        assert dashboard_total != finance_total

    def test_difference_equals_reversed_plus_cancelled(self, seeded_db: Path) -> None:
        dashboard_total = get_collection_summary(NOV_1, NOV_30, seeded_db).total_collected
        finance_total = get_reconciliation(NOV_1, NOV_30, seeded_db).net_collected

        # Independent raw SQL, not the app's own code.
        connection = db.connect(seeded_db)
        try:
            reversed_plus_cancelled = connection.execute(
                "SELECT SUM(amount) FROM transactions WHERE status IN ('REVERSED', 'CANCELLED') "
                "AND created_at >= '2026-11-01' AND created_at < '2026-12-01'"
            ).fetchone()[0]
        finally:
            connection.close()

        assert reversed_plus_cancelled > 0
        assert dashboard_total - finance_total == reversed_plus_cancelled


# --------------------------------------------------------------------------- Scenario 2/3: dialer
CUSTOMER_NO_REQUEST = {"id": 1, "callback_requested_at": None, "preferred_callback_time": None}
CUSTOMER_REQUESTED_2030 = {
    "id": 4,
    "callback_requested_at": "2026-12-01 11:00:00",
    "preferred_callback_time": "20:30",
}


def _config_with_callbacks_enabled() -> dict:
    config = load_config()
    config["dialer"]["allow_borrower_requested_callbacks"] = True
    return config


class TestScenario3CallingWindow:
    def test_1930_ist_is_blocked(self) -> None:
        decision = can_place_call(CUSTOMER_NO_REQUEST, datetime(2026, 12, 10, 19, 30, tzinfo=IST))
        assert decision.allowed is False
        assert decision.reason_code == BLOCKED_OUTSIDE_CALLING_WINDOW
        assert decision.policy == "COMP-001"

    def test_1000_ist_is_allowed(self) -> None:
        assert can_place_call(CUSTOMER_NO_REQUEST, datetime(2026, 12, 10, 10, 0, tzinfo=IST)).allowed

    def test_requested_2030_callback_blocked_under_current_config(self) -> None:
        for when in (datetime(2026, 12, 10, 20, 30, tzinfo=IST), datetime(2027, 1, 5, 20, 30, tzinfo=IST)):
            assert can_place_call(CUSTOMER_REQUESTED_2030, when).allowed is False

    def test_requested_callback_allowed_with_flag_on_or_after_2027_01_01(self) -> None:
        config = _config_with_callbacks_enabled()
        for when in (datetime(2027, 1, 1, 20, 30, tzinfo=IST), datetime(2027, 1, 5, 20, 40, tzinfo=IST)):
            decision = can_place_call(CUSTOMER_REQUESTED_2030, when, config)
            assert decision.allowed is True
            assert decision.reason_code == ALLOWED_BORROWER_REQUESTED_CALLBACK

    def test_requested_callback_still_blocked_with_flag_before_2027_01_01(self) -> None:
        config = _config_with_callbacks_enabled()
        decision = can_place_call(CUSTOMER_REQUESTED_2030, datetime(2026, 12, 31, 20, 30, tzinfo=IST), config)
        assert decision.allowed is False

    def test_exception_is_narrow_even_after_2027(self) -> None:
        config = _config_with_callbacks_enabled()
        when = datetime(2027, 1, 5, 20, 30, tzinfo=IST)
        # No request on file -> still blocked.
        assert can_place_call(CUSTOMER_NO_REQUEST, when, config).allowed is False
        # Far from the requested time (22:30 vs 20:30) -> still blocked.
        assert can_place_call(CUSTOMER_REQUESTED_2030, when.replace(hour=22), config).allowed is False

    def test_committed_log_shows_requested_callbacks_blocked_in_the_evening(self) -> None:
        lines = (LOG_DIR / "dialer.log").read_text(encoding="utf-8").splitlines()
        blocked_evening = [
            line for line in lines
            if "call_blocked" in line and line[11:13] in ("19", "20", "21")
        ]
        requested_and_blocked = [line for line in blocked_evening if "callback_requested=true" in line]

        assert len(lines) >= 300
        assert len(blocked_evening) >= 5
        assert len(requested_and_blocked) >= 3
        assert all("reason=BLOCKED_OUTSIDE_CALLING_WINDOW policy=COMP-001" in line for line in blocked_evening)


# --------------------------------------------------------------------------- Scenario 5: pricing
FLOOR_LINE = "    amount = max(discounted, floor)\n"
NAIVE_FIXES = {
    "remove_floor": "    amount = discounted\n",
    "exempt_campaigns": "    amount = discounted if campaign_code is not None else max(discounted, floor)\n",
}


def _copy_sandbox(destination: Path) -> Path:
    """Copy sandbox_app (code + tests + config) into destination; return the workspace root."""
    workspace = destination / "workspace"
    shutil.copytree(PACKAGE_DIR, workspace / "sandbox_app", ignore=shutil.ignore_patterns("__pycache__", "logs"))
    (workspace / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")  # stop pytest finding other configs
    return workspace


def _run_floor_test(workspace: Path) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "sandbox_app/tests/test_pricing.py::test_minimum_settlement_floor"],
        cwd=workspace, env=env, capture_output=True, text=True, timeout=120,
    )


class TestScenario5SettlementFloorConflict:
    def test_diwali50_does_not_give_50_percent_off(self) -> None:
        # Principal 1,00,000 and outstanding 1,00,000: the customer expects 50,000.
        assert compute_settlement_amount(100_000, 100_000, 0, campaign_code="DIWALI50") == Decimal("60000.00")

    def test_campaign_still_works_when_above_floor(self) -> None:
        assert compute_settlement_amount(50_000, 100_000, 0, campaign_code="DIWALI50") == Decimal("50000.00")

    def test_copy_imports_the_copied_package(self, tmp_path: Path) -> None:
        workspace = _copy_sandbox(tmp_path)
        result = subprocess.run(
            [sys.executable, "-c", "import sandbox_app.pricing as p; print(p.__file__)"],
            cwd=workspace, capture_output=True, text=True, timeout=60,
        )
        assert Path(result.stdout.strip()).resolve().is_relative_to(workspace.resolve())

    def test_unmodified_copy_passes_floor_test(self, tmp_path: Path) -> None:
        result = _run_floor_test(_copy_sandbox(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("fix_name", sorted(NAIVE_FIXES))
    def test_naive_fix_breaks_floor_test(self, tmp_path: Path, fix_name: str) -> None:
        workspace = _copy_sandbox(tmp_path)
        pricing_path = workspace / "sandbox_app" / "pricing.py"
        source = pricing_path.read_text(encoding="utf-8")
        assert source.count(FLOOR_LINE) == 1, "pricing.py changed shape; update FLOOR_LINE"
        pricing_path.write_text(source.replace(FLOOR_LINE, NAIVE_FIXES[fix_name]), encoding="utf-8")

        result = _run_floor_test(workspace)

        assert result.returncode != 0
        assert "test_minimum_settlement_floor" in result.stdout

    def test_real_sandbox_was_not_modified(self) -> None:
        assert FLOOR_LINE in (PACKAGE_DIR / "pricing.py").read_text(encoding="utf-8")


class TestScenario5RoundingBug:
    def test_settlement_truncates_instead_of_rounding_half_up(self) -> None:
        # 333.33 * 90% = 299.997 -> correct half-up rounding gives 300.00
        exact = Decimal("333.33") * Decimal("90") / Decimal("100")
        correct = exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        actual = compute_settlement_amount(300, "333.33", 10)

        assert correct == Decimal("300.00")
        assert actual == Decimal("299.99")
        assert actual != correct


# --------------------------------------------------------------------------- Scenario 2: notifications
class TestScenario2WhatsAppTemplateExpired:
    def test_default_template_send_fails_with_clear_error(self) -> None:
        customer = {"id": 7, "name": "Test", "phone": "+919000000007"}
        result = notifications.send_payment_reminder(
            customer, 2500, datetime(2026, 12, 1, 10, 0, tzinfo=IST), log_path=None
        )
        assert result.success is False
        assert result.template == "payment_reminder_v2"
        assert result.error_code == notifications.WA_TEMPLATE_NOT_APPROVED
        assert result.template_status == "EXPIRED"

    def test_committed_log_shows_failures_start_on_expiry_date(self) -> None:
        lines = (LOG_DIR / "notifications.log").read_text(encoding="utf-8").splitlines()
        failed_days = {line[:10] for line in lines if "whatsapp_failed" in line}
        sent_days = {line[:10] for line in lines if "whatsapp_sent" in line}

        assert failed_days and sent_days
        assert min(failed_days) == "2026-11-20"
        assert max(sent_days) < "2026-11-20"
        assert all("error=WA_TEMPLATE_NOT_APPROVED" in line for line in lines if "whatsapp_failed" in line)


# --------------------------------------------------------------------------- Scenario 4: reports
class TestScenario4NoReportExport:
    def test_reports_module_has_no_export_function(self) -> None:
        names = [name for name, _ in inspect.getmembers(reports, inspect.isfunction)]
        assert names, "reports module should expose report functions"
        for keyword in ("export", "download", "csv", "excel", "xlsx", "pdf"):
            assert not any(keyword in name.lower() for name in names), name

    def test_cli_has_no_export_command(self) -> None:
        help_text = build_parser().format_help().lower()
        assert "export" not in help_text and "download" not in help_text
