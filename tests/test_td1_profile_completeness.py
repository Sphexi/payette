"""TD1 → profile completeness: reason-coded exemptions, HD/F1/Y, no-tax.

Covers the non-integration layers of TD1 profile completeness:

* :func:`payette.services.payruns.resolve_cpp_period` — the reason-coded CPP
  treatment including CPT30 mid-year ``PM`` proration and period zeroing;
* the :class:`~payette.models.employee.Employee` reason validators and the
  box-28 full-year helpers;
* the calculation-boundary wiring — ``_ontario_y`` (dependant counts → the T4127
  factor ``Y`` dollar amount) and ``_to_vendor_request`` passing HD/F1/Y through.

The per-period wiring inside the pay-run service (exemption zeroing, HD/F1/Y in
the request, ``no_income_tax`` line zeroing, CPT30 by pay date) is asserted in
``test_payruns.py`` against the recording-engine stub; the year-end box-28
behaviour in ``test_yearend.py``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from payette.engine import interface
from payette.engine.interface import DeductionRequest
from payette.engine.tax_config import default_formula_constants
from payette.models.employee import Employee
from payette.services.payruns import resolve_cpp_period

_TAX_YEAR = 2026


def _employee(**overrides: object) -> Employee:
    """A valid working-age (DOB 1990) salaried employee, with overrides."""
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": "046454286",
        "date_of_birth": date(1990, 3, 4),
        "province_of_employment": "ON",
        "pay_period": 26,
        "pay_rate": Decimal("2500.00"),
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


# ── resolve_cpp_period ──────────────────────────────────────────────────────


def test_resolve_cpp_none_contributes_full_year() -> None:
    zero, pm = resolve_cpp_period(_employee(), _TAX_YEAR, date(_TAX_YEAR, 6, 15))
    assert zero is False
    assert pm == 12


def test_resolve_cpp_age_reason_is_not_an_exemption() -> None:
    # 'age' is informational — CPP is governed by PM, never zeroed by the reason.
    zero, pm = resolve_cpp_period(
        _employee(cpp_exempt_reason="age"), _TAX_YEAR, date(_TAX_YEAR, 6, 15)
    )
    assert zero is False
    assert pm == 12


@pytest.mark.parametrize("reason", ["excluded_employment", "other"])
def test_resolve_cpp_full_year_statutory_exemption_zeroes(reason: str) -> None:
    zero, pm = resolve_cpp_period(
        _employee(cpp_exempt_reason=reason), _TAX_YEAR, date(_TAX_YEAR, 6, 15)
    )
    assert zero is True
    assert pm >= 1  # a valid engine input even though the base is zeroed


def test_resolve_cpp_cpt30_midyear_prorates_pm_and_zeroes_after_effective() -> None:
    emp = _employee(cpp_exempt_reason="cpt30_election", cpt30_effective_date=date(_TAX_YEAR, 6, 1))
    # Contributory months are Jan-May (the months before June) → PM = 5.
    zero_before, pm_before = resolve_cpp_period(emp, _TAX_YEAR, date(_TAX_YEAR, 5, 15))
    assert zero_before is False
    assert pm_before == 5
    # A pay date on/after the effective date contributes nothing, same PM.
    zero_after, pm_after = resolve_cpp_period(emp, _TAX_YEAR, date(_TAX_YEAR, 6, 15))
    assert zero_after is True
    assert pm_after == 5


def test_resolve_cpp_cpt30_in_effect_all_year_is_full_exemption() -> None:
    emp = _employee(
        cpp_exempt_reason="cpt30_election", cpt30_effective_date=date(_TAX_YEAR - 1, 12, 1)
    )
    zero, pm = resolve_cpp_period(emp, _TAX_YEAR, date(_TAX_YEAR, 3, 15))
    assert zero is True
    assert pm >= 1


def test_resolve_cpp_cpt30_effective_next_year_contributes_normally() -> None:
    emp = _employee(
        cpp_exempt_reason="cpt30_election", cpt30_effective_date=date(_TAX_YEAR + 1, 1, 1)
    )
    zero, pm = resolve_cpp_period(emp, _TAX_YEAR, date(_TAX_YEAR, 6, 15))
    assert zero is False
    assert pm == 12


# ── Employee model: validators + box-28 helpers ─────────────────────────────


def test_invalid_reasons_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _employee(cpp_exempt_reason="bogus")
    with pytest.raises(ValidationError):
        _employee(ei_exempt_reason="bogus")


def test_cpt30_date_only_permitted_for_a_cpt30_election() -> None:
    with pytest.raises(ValidationError):
        _employee(cpp_exempt_reason="other", cpt30_effective_date=date(_TAX_YEAR, 6, 1))
    # Permitted for a CPT30 election.
    emp = _employee(cpp_exempt_reason="cpt30_election", cpt30_effective_date=date(_TAX_YEAR, 6, 1))
    assert emp.cpt30_effective_date == date(_TAX_YEAR, 6, 1)


def test_new_money_and_count_fields_reject_negatives() -> None:
    with pytest.raises(ValidationError):
        _employee(prescribed_zone_deduction=Decimal("-1"))
    with pytest.raises(ValidationError):
        _employee(authorized_annual_deductions=Decimal("-1"))
    with pytest.raises(ValidationError):
        _employee(on_dependants_count=-1)


def test_exemption_predicates() -> None:
    assert _employee().has_cpp_exemption is False
    assert _employee(cpp_exempt_reason="age").has_cpp_exemption is False
    assert _employee(cpp_exempt_reason="other").has_cpp_exemption is True
    assert _employee().has_ei_exemption is False
    assert _employee(ei_exempt_reason="non_arms_length").has_ei_exemption is True


def test_cpp_exempt_full_year_box28() -> None:
    assert _employee().cpp_exempt_full_year(_TAX_YEAR) is False
    assert _employee(cpp_exempt_reason="age").cpp_exempt_full_year(_TAX_YEAR) is False
    assert _employee(cpp_exempt_reason="excluded_employment").cpp_exempt_full_year(_TAX_YEAR)
    # CPT30 mid-year → NOT full-year (box 28 blank); in effect before the year → full-year.
    midyear = _employee(
        cpp_exempt_reason="cpt30_election", cpt30_effective_date=date(_TAX_YEAR, 6, 1)
    )
    assert midyear.cpp_exempt_full_year(_TAX_YEAR) is False
    all_year = _employee(
        cpp_exempt_reason="cpt30_election", cpt30_effective_date=date(_TAX_YEAR - 1, 11, 1)
    )
    assert all_year.cpp_exempt_full_year(_TAX_YEAR) is True


# ── Calculation-boundary wiring: _ontario_y + _to_vendor_request ────────────


def _req(**overrides: object) -> DeductionRequest:
    base: dict[str, object] = {
        "province": "ON",
        "pay_period": 26,
        "gross_pay": Decimal("2500.00"),
    }
    base.update(overrides)
    return DeductionRequest(**base)  # type: ignore[arg-type]


_CONSTANTS = default_formula_constants("2026-01")


def test_ontario_y_zero_for_non_ontario_or_no_dependants() -> None:
    assert interface._ontario_y(
        _req(province="BC", on_dependants_children=3), _CONSTANTS
    ) == Decimal(0)
    assert interface._ontario_y(_req(province="ON"), _CONSTANTS) == Decimal(0)


def test_ontario_y_shipped_per_dependant_amount_is_554() -> None:
    # Locks in the browser-confirmed 2026 T4127 figure (Form TD1ON), now carried in the
    # edition config residue. Indexed annually — update the config when it changes.
    assert _CONSTANTS.ontario_tax_reduction_per_dependant == Decimal("554")
    y = interface._ontario_y(_req(on_dependants_children=2, on_dependants_disabled=1), _CONSTANTS)
    assert y == Decimal("554") * 3


def test_ontario_y_is_amount_times_total_dependants() -> None:
    y = interface._ontario_y(_req(on_dependants_children=2, on_dependants_disabled=1), _CONSTANTS)
    assert y == Decimal("554") * 3


def test_ontario_y_uses_the_edition_residue_amount() -> None:
    # Factor Y follows the config's per-dependant residue value, so a future-year
    # config with a changed amount is honoured (not a hard-coded literal).
    constants = _CONSTANTS.model_copy(
        update={"ontario_tax_reduction_per_dependant": Decimal("600")}
    )
    y = interface._ontario_y(_req(on_dependants_children=1, on_dependants_disabled=1), constants)
    assert y == Decimal("600") * 2


def test_to_vendor_request_passes_hd_f1_and_y() -> None:
    req = _req(
        prescribed_zone=Decimal("2200.00"),
        annual_deductions=Decimal("500.00"),
    )
    vendor = interface._to_vendor_request(req, y_amount=Decimal("1108.00"))
    assert vendor.prescribed_zone == Decimal("2200.00")
    assert vendor.annual_deductions == Decimal("500.00")
    assert vendor.dependants_for_reduction == Decimal("1108.00")
