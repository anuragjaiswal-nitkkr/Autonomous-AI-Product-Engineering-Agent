from decimal import Decimal

import pytest

from sandbox_app.pricing import compute_settlement_amount


def test_no_discount_returns_outstanding() -> None:
    assert compute_settlement_amount(100_000, 80_000, 0) == Decimal("80000.00")


def test_agent_discount_is_applied() -> None:
    assert compute_settlement_amount(50_000, 100_000, 10) == Decimal("90000.00")


def test_minimum_settlement_floor() -> None:
    """FIN-012: settlement is never below 60% of principal.

    The floor applies to all settlements including campaigns.
    """
    assert compute_settlement_amount(100_000, 100_000, 70) == Decimal("60000.00")
    assert compute_settlement_amount(100_000, 100_000, 0, campaign_code="DIWALI50") == Decimal("60000.00")
    assert compute_settlement_amount(200_000, 150_000, 0, campaign_code="DIWALI50") == Decimal("120000.00")


def test_campaign_discount_applied_when_above_floor() -> None:
    # 50% of 100,000 = 50,000, which is above the floor (60% of 50,000 = 30,000).
    assert compute_settlement_amount(50_000, 100_000, 0, campaign_code="DIWALI50") == Decimal("50000.00")
    assert compute_settlement_amount(50_000, 100_000, 0, campaign_code="NEWYEAR20") == Decimal("80000.00")


def test_larger_of_agent_and_campaign_discount_wins() -> None:
    assert compute_settlement_amount(50_000, 100_000, 30, campaign_code="NEWYEAR20") == Decimal("70000.00")


def test_never_asks_more_than_outstanding() -> None:
    # Floor would be 60,000 but the borrower only owes 30,000.
    assert compute_settlement_amount(100_000, 30_000, 0) == Decimal("30000.00")


def test_result_has_two_decimal_places() -> None:
    assert compute_settlement_amount(10_000, 12_345, 10).as_tuple().exponent == -2


def test_unknown_campaign_raises() -> None:
    with pytest.raises(ValueError):
        compute_settlement_amount(100_000, 100_000, 0, campaign_code="FAKE99")


@pytest.mark.parametrize("bad_discount", [-1, 101])
def test_invalid_discount_raises(bad_discount: int) -> None:
    with pytest.raises(ValueError):
        compute_settlement_amount(100_000, 100_000, bad_discount)
