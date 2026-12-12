"""Settlement pricing: how much a borrower must pay to close a loan with a one-time settlement.

Policy reference: FIN-012 Minimum Settlement Floor
(sandbox_app/docs/policies/FIN-012_settlement_floor.md).

Money is handled with Decimal, never float, so 0.1 + 0.2 style errors cannot creep in.
"""

from decimal import ROUND_DOWN, Decimal
from typing import Any, Mapping

from sandbox_app.config import load_config

# FIN-012: a settlement may never be lower than this share of the original principal.
MINIMUM_SETTLEMENT_FLOOR_PCT = Decimal("60")

MONEY_QUANTUM = Decimal("0.01")
HUNDRED = Decimal("100")

Number = int | float | str | Decimal


def compute_settlement_amount(
    principal: Number,
    outstanding: Number,
    discount_pct: Number,
    campaign_code: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> Decimal:
    """Return the settlement amount in rupees, with 2 decimal places.

    Steps:
      1. Effective discount = the larger of the agent's discount and the campaign discount.
      2. Discounted amount  = outstanding * (100 - discount) / 100.
      3. Apply the FIN-012 floor: never below 60% of principal.
      4. Never ask for more than the borrower actually owes (outstanding).
    """
    principal_d = _to_decimal(principal)
    outstanding_d = _to_decimal(outstanding)
    discount_d = _to_decimal(discount_pct)

    if principal_d <= 0:
        raise ValueError("principal must be positive")
    if outstanding_d < 0:
        raise ValueError("outstanding cannot be negative")
    if not Decimal("0") <= discount_d <= HUNDRED:
        raise ValueError("discount_pct must be between 0 and 100")

    effective_discount = discount_d
    if campaign_code is not None:
        campaign_discount = _campaign_discount(campaign_code, config)
        effective_discount = max(effective_discount, campaign_discount)

    discounted = outstanding_d * (HUNDRED - effective_discount) / HUNDRED

    floor = principal_d * MINIMUM_SETTLEMENT_FLOOR_PCT / HUNDRED
    amount = max(discounted, floor)

    amount = min(amount, outstanding_d)
    return _round_money(amount)


def _campaign_discount(campaign_code: str, config: Mapping[str, Any] | None) -> Decimal:
    """Look up a campaign's discount percentage in config.json."""
    campaigns = (config if config is not None else load_config())["pricing"]["campaigns"]
    if campaign_code not in campaigns:
        raise ValueError(f"unknown campaign code: {campaign_code}")
    return _to_decimal(campaigns[campaign_code]["discount_pct"])


def _to_decimal(value: Number) -> Decimal:
    """Convert via str() so a float like 0.1 becomes Decimal('0.1'), not its binary approximation."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _round_money(amount: Decimal) -> Decimal:
    """Round to paise (2 decimal places)."""
    return amount.quantize(MONEY_QUANTUM, rounding=ROUND_DOWN)
