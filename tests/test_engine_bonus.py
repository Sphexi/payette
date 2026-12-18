"""Offline tests for the vendored low-income bonus rule (T4127 ``$5,000`` shortcut).

The T4127 note reads: *"If the result above is less than or equal to $5,000, deduct
15% tax (10% in Quebec) from the bonus or retroactive pay increase."* That flat
federal rate tracks the **lowest federal bracket rate**, which the 2026 (122nd)
edition cut from 15% to 14%. The vendored engine previously hard-coded ``0.15``; a
Session-13 local patch (see ``engine/vendor/PROVENANCE.md``) sources the rate from the
edition's lowest federal bracket instead, so it stays correct across editions.

These tests exercise the vendored ``_calc_bonus`` directly (no network, no real CRA
data) to lock in that the shortcut uses the **edition-supplied** lowest federal rate
and can never silently regress to a hard-coded literal. Penny-for-penny validation of
the full engine against CRA PDOC remains ``tests/test_engine_crosscheck.py`` (network).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from payette.engine.tax_config import default_formula_constants
from payette.engine.vendor.payroll_calc.calculator import _calc_bonus
from payette.engine.vendor.payroll_calc.config import PayPeriod, Province
from payette.engine.vendor.payroll_calc.data.schema import (
    CraData,
    JurisdictionParams,
    TaxBracket,
)
from payette.engine.vendor.payroll_calc.models import DeductionRequest
from payette.engine.vendor.payroll_calc.rounding import round_tax


def _residue(lowest_federal_rate: Decimal = Decimal("0.14")):
    """Default residue with the given lowest federal rate (unused by the shortcut)."""
    return default_formula_constants("2026-01").to_vendor_residue(
        federal_lowest_rate=lowest_federal_rate
    )


def _cra(lowest_federal_rate: Decimal) -> CraData:
    """Minimal CraData whose only meaningful field is the lowest federal rate."""
    return CraData(
        federal=JurisdictionParams(
            brackets=[
                TaxBracket(threshold=Decimal("0"), rate=lowest_federal_rate, constant=Decimal("0"))
            ]
        ),
        provinces={
            Province.ON.value: JurisdictionParams(
                brackets=[
                    TaxBracket(
                        threshold=Decimal("0"), rate=Decimal("0.0505"), constant=Decimal("0")
                    )
                ]
            )
        },
    )


def _request(bonus: Decimal) -> DeductionRequest:
    return DeductionRequest(
        province=Province.ON,
        pay_period=PayPeriod.BIWEEKLY,
        gross_pay=Decimal("100"),
        bonus=bonus,
    )


@pytest.mark.parametrize("rate", [Decimal("0.14"), Decimal("0.15"), Decimal("0.10")])
def test_low_income_bonus_uses_edition_lowest_federal_rate(rate: Decimal) -> None:
    """Under $5,000 annual income, bonus tax = edition lowest federal rate x bonus."""
    bonus = Decimal("500")
    # A_with = A_periodic + (bonus - F5B) = 1000 + (500 - 0) = 1500 <= 5000 -> shortcut.
    result = _calc_bonus(
        _request(bonus),
        _cra(rate),
        A_periodic=Decimal("1000"),
        F5B=Decimal("0"),
        residue=_residue(rate),
    )
    assert result == round_tax(rate * bonus)


def test_2026_edition_low_income_bonus_is_14_percent_not_15() -> None:
    """Regression guard: the 2026 (14%) edition must not withhold the stale 15%."""
    bonus = Decimal("500")
    result = _calc_bonus(
        _request(bonus),
        _cra(Decimal("0.14")),
        A_periodic=Decimal("1000"),
        F5B=Decimal("0"),
        residue=_residue(),
    )
    assert result == Decimal("70.00")  # 0.14 x 500
    assert result != Decimal("75.00")  # 0.15 x 500 (pre-2026 stale literal)


def test_low_income_threshold_boundary_at_5000() -> None:
    """A_with exactly $5,000 takes the flat-rate shortcut (<=, inclusive)."""
    bonus = Decimal("1000")
    # A_with = 4000 + (1000 - 0) = 5000, exactly on the boundary.
    result = _calc_bonus(
        _request(bonus),
        _cra(Decimal("0.14")),
        A_periodic=Decimal("4000"),
        F5B=Decimal("0"),
        residue=_residue(),
    )
    assert result == round_tax(Decimal("0.14") * bonus)
