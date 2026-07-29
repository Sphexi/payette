"""Unit tests for the employer-side contribution rule (``engine/employer_side``).

Verifies employer CPP and CPP2 equal the employee amounts and
employer EI is the employee premium x 1.4, rounded to the cent.
"""

from __future__ import annotations

from decimal import Decimal

from payette.engine.employer_side import employer_contribution
from payette.engine.interface import DeductionResponse

# The 2026 employer EI multiplier, now edition-sourced and supplied by
# the caller. Tests pass it explicitly to exercise the employer-side rule.
_EI_MULTIPLIER = Decimal("1.4")


def _response(**overrides: Decimal | None) -> DeductionResponse:
    """A DeductionResponse with sensible defaults for employer-side tests."""
    base: dict[str, Decimal | None] = {
        "federal_tax": Decimal("100.00"),
        "provincial_tax": Decimal("50.00"),
        "total_tax": Decimal("150.00"),
        "cpp_total": Decimal("55.50"),
        "cpp_base_portion": Decimal("46.17"),
        "cpp2": Decimal("0.00"),
        "ei_premium": Decimal("16.30"),
        "total_deductions": Decimal("221.80"),
        "bonus_tax": None,
        "annual_taxable_income": Decimal("50000.00"),
        "basic_federal_tax": Decimal("5000.00"),
        "annual_federal_tax": Decimal("5000.00"),
        "basic_provincial_tax": Decimal("2500.00"),
        "annual_provincial_tax": Decimal("2500.00"),
    }
    base.update(overrides)
    return DeductionResponse(**base)  # type: ignore[arg-type]


def test_employer_cpp_matches_employee() -> None:
    emp = employer_contribution(_response(cpp_total=Decimal("55.50")), ei_multiplier=_EI_MULTIPLIER)
    assert emp.employer_cpp == Decimal("55.50")


def test_employer_cpp2_matches_employee() -> None:
    emp = employer_contribution(_response(cpp2=Decimal("12.34")), ei_multiplier=_EI_MULTIPLIER)
    assert emp.employer_cpp2 == Decimal("12.34")


def test_employer_ei_is_1_4x_and_rounded() -> None:
    # 16.30 x 1.4 = 22.82 exactly.
    emp = employer_contribution(
        _response(ei_premium=Decimal("16.30")), ei_multiplier=_EI_MULTIPLIER
    )
    assert emp.employer_ei == Decimal("22.82")


def test_employer_ei_rounds_half_up() -> None:
    # 10.11 x 1.4 = 14.154 → 14.15 (round half up on the third decimal).
    emp = employer_contribution(
        _response(ei_premium=Decimal("10.11")), ei_multiplier=_EI_MULTIPLIER
    )
    assert emp.employer_ei == Decimal("14.15")


def test_total_is_sum_of_parts() -> None:
    emp = employer_contribution(
        _response(cpp_total=Decimal("55.50"), cpp2=Decimal("5.00"), ei_premium=Decimal("16.30")),
        ei_multiplier=_EI_MULTIPLIER,
    )
    assert emp.total == emp.employer_cpp + emp.employer_cpp2 + emp.employer_ei
    assert emp.total == Decimal("55.50") + Decimal("5.00") + Decimal("22.82")


def test_ei_multiplier_is_applied_from_the_argument() -> None:
    # The multiplier is now edition-sourced and supplied by the caller:
    # a different multiplier changes the employer EI accordingly.
    emp = employer_contribution(
        _response(ei_premium=Decimal("10.00")), ei_multiplier=Decimal("1.5")
    )
    assert emp.employer_ei == Decimal("15.00")
