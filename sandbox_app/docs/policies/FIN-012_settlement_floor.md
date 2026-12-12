# FIN-012 — Minimum Settlement Floor

> **Internal policy summary.** Owned by Finance. Changes require approval from the CFO's office.

| Field | Value |
|---|---|
| Policy owner | Finance |
| Applies to | Every one-time settlement offer, including marketing campaign offers |
| Enforced in | `sandbox_app/pricing.py` (`compute_settlement_amount`, `MINIMUM_SETTLEMENT_FLOOR_PCT`) |
| Guarded by | `sandbox_app/tests/test_pricing.py::test_minimum_settlement_floor` |

## Rule

1. A settlement amount must **never be lower than 60% of the loan's original principal**.
2. The floor applies to **all** settlements: agent-negotiated discounts **and** campaign discounts
   (e.g. DIWALI50, NEWYEAR20). Campaigns cannot override it.
3. A settlement never asks for more than the borrower actually owes (the outstanding amount).
4. Amounts are in rupees, rounded to 2 decimal places (paise), half-up.

## Why

Settling below 60% of principal produces a loss the lender's provisioning model does not allow
for, and must be reported to the credit committee. Only Finance can authorise an exception,
case by case, outside the system.

## Example

| Principal | Outstanding | Discount | Discounted | Floor (60% of principal) | Settlement |
|---|---|---|---|---|---|
| 1,00,000 | 1,00,000 | DIWALI50 (50%) | 50,000 | 60,000 | **60,000** |
| 50,000 | 1,00,000 | DIWALI50 (50%) | 50,000 | 30,000 | **50,000** |
| 1,00,000 | 30,000 | none | 30,000 | 60,000 | **30,000** (capped at outstanding) |
