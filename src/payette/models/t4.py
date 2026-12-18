# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""T4 slip and T4 Summary domain models.

Typed representations of a year-end **T4 slip** (one per employee per tax year,
mirroring the ``t4_slip`` table) and the computed **T4 Summary** (the totals
across all of a tax year's slips plus the employer's CPP/CPP2/EI portions).

Box list and rules are confirmed against CRA **RC4120** (*Employers' Guide —
Filing the T4 Slip and Summary*) — no invented boxes or semantics. The
boxes Payette reports are those it has source figures for from ``pay_line``:

* **14** Employment income — Σ (gross + bonus).
* **16** Employee's CPP contributions — Σ cpp.
* **16A** Employee's second CPP (CPP2) contributions — Σ cpp2.
* **18** Employee's EI premiums — Σ ei.
* **20** RPP contributions — Σ rpp.
* **22** Income tax deducted — Σ (federal + provincial).
* **24** EI insurable earnings — Σ insurable base, capped at the year's EI
  maximum insurable earnings.
* **26** CPP/QPP pensionable earnings — Σ pensionable base, capped at the year's
  **YAMPE** (additional maximum pensionable earnings, RC4120 Rev.25 — *not* the
  YMPE, which is the first ceiling only).
* **44** Union dues — Σ union_dues.
* **46** Charitable donations — Σ charitable donations deducted (RC4120 box 46).
* **52** Pension adjustment — operator/plan-administrator-supplied PA (RC4120 box
  52 + T4084), dollars only; carried, not computed from lines.

Boxes 24 and 26 use each line's insurable/pensionable base — normally *gross +
bonus*, but a line may carry a reduced ``cpp_pensionable_earnings`` /
``ei_insurable_earnings`` (RC4120 box-26 exclusion of non-pensionable-period pay:
before/at the month turned 18, after the month turned 70, disability, CPT30). The
_SlipAccumulator holds the insurable/pensionable bases separately from box 14 so
this exclusion (and taxable-benefit splits) changes only the base,
not box 14. Quebec boxes (17 QPP, 17A QPP2, 55/56 QPIP) are reported on a
QC-province-of-employment slip; CPP (16/16A) and QPP (17/17A) are
mutually exclusive per slip. QPP/QPIP are remitted to Revenu Québec (RL-1), so —
unlike CPP/EI — they are **not** totalled on the CRA T4 Summary.

All monetary fields are :class:`~decimal.Decimal`; stored as canonical
decimal TEXT in SQLite. The models are frozen.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator


class T4Slip(BaseModel):
    """One employee's T4 slip for one tax year (one ``t4_slip`` row).

    Mirrors the ``t4_slip`` table (boxes only; the employee identity, SIN, and
    address are joined from the ``employee`` row at render/serialize time). The
    model is frozen; ``id`` is ``None`` before the row is upserted.

    An employee who works in more than one province/territory in a year gets one
    slip per province (RC4120); the slip identity is therefore ``(tax_year,
    employee_id, province_of_employment, sequence)``. ``sequence`` is 0 for the
    single slip per province today; it exists so a future Other-Information
    overflow slip or a Quebec QPP/QPIP slip can add a second slip for
    the same ``(employee, province)`` without another identity migration.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        tax_year: The calendar tax year the slip covers.
        employee_id: The employee the slip is for.
        province_of_employment: Province/territory of employment this slip covers
            (T4 box 10); one slip per distinct value in the year.
        sequence: Disambiguator within one ``(tax_year, employee_id, province)``;
            0 today (reserved for overflow/QC slips).
        box_14_employment_income: Box 14 — total employment income (gross + bonus).
        box_16_employee_cpp: Box 16 — employee's CPP contributions.
        box_16a_employee_cpp2: Box 16A — employee's second CPP (CPP2) contributions.
        box_17_employee_qpp: Box 17 — employee's QPP contributions (Quebec). Mutually
            exclusive with box 16 per slip; ``0`` on a non-Quebec slip.
        box_17a_employee_qpp2: Box 17A — employee's second QPP (QPP2) contributions
            (Quebec). Mutually exclusive with box 16A; ``0`` on a non-Quebec slip.
        box_18_employee_ei: Box 18 — employee's EI premiums.
        box_20_rpp: Box 20 — registered-pension-plan contributions.
        box_22_income_tax: Box 22 — income tax deducted (federal + provincial).
        box_24_ei_insurable: Box 24 — EI insurable earnings (capped at the year's
            maximum insurable earnings).
        box_26_cpp_pensionable: Box 26 — CPP pensionable earnings (capped at the
            year's YAMPE, the additional maximum pensionable earnings).
        box_44_union_dues: Box 44 — union dues.
        box_46_charitable_donations: Box 46 — charitable donations deducted.
        box_55_qpip_premiums: Box 55 — employee's QPIP premiums (Quebec); ``0`` on a
            non-Quebec slip. Remitted to Revenu Québec, not summed on the T4 Summary.
        box_56_qpip_insurable: Box 56 — QPIP insurable earnings (Quebec, capped at
            the year's QPIP maximum insurable earnings); ``0`` on a non-Quebec slip.
        box_52_pension_adjustment: Box 52 — pension adjustment (operator/plan-
            administrator-supplied, dollars only; not computed from lines).
        fisher_gross_income: Self-employed fisher gross income (Other Information
            code 78), operator-entered, or ``None`` when the employee is not a
            fisher (box 29 code 17). Not a numbered box; emitted as an Other
            Information code. Preserved across a recompute like box 52.
        fisher_type: Fisher type — ``1`` (net partnership → code 79) or ``2``
            (shareperson → code 80), or ``None``. Selects which of codes 79/80 is
            emitted; the amount for 79/80 is box 24 (RC4120).
        eligible_psw_income: Eligible personal support worker income (Other
            Information code 96, a portion of box 14), operator-entered per slip;
            ``0`` when none. Preserved across a recompute like box 52.
        report_type_code: Amended/cancelled marker (RC4120): ``"O"`` original,
            ``"A"`` amended, ``"C"`` cancelled. Default ``"O"``; operator-set and
            preserved across a recompute.
        amendment_note: Optional per-slip reason the slip was amended/cancelled;
            joined into the summary's ``fileramendmentnote`` at amendment assembly.
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    tax_year: int
    employee_id: int
    province_of_employment: str = ""
    sequence: int = 0

    box_14_employment_income: Decimal = Decimal("0")
    box_16_employee_cpp: Decimal = Decimal("0")
    box_16a_employee_cpp2: Decimal = Decimal("0")
    box_17_employee_qpp: Decimal = Decimal("0")
    box_17a_employee_qpp2: Decimal = Decimal("0")
    box_18_employee_ei: Decimal = Decimal("0")
    box_20_rpp: Decimal = Decimal("0")
    box_22_income_tax: Decimal = Decimal("0")
    box_24_ei_insurable: Decimal = Decimal("0")
    box_26_cpp_pensionable: Decimal = Decimal("0")
    box_44_union_dues: Decimal = Decimal("0")
    box_46_charitable_donations: Decimal = Decimal("0")
    box_55_qpip_premiums: Decimal = Decimal("0")
    box_56_qpip_insurable: Decimal = Decimal("0")
    box_52_pension_adjustment: Decimal = Decimal("0")

    # Self-employed fisher (box 29 code 17) — operator-entered, per-slip; not a
    # numbered box (emitted as Other Information 78/79/80). ``None`` = not a fisher.
    fisher_gross_income: Decimal | None = None
    fisher_type: int | None = None

    # Other Information code 96, a portion of box 14; never exceeds it.
    eligible_psw_income: Decimal = Decimal("0")

    # Amended/cancelled returns (RC4120 / t4.xsd slipDataType).
    # ``report_type_code`` is 'O' (original), 'A' (amended), or 'C' (cancelled);
    # ``amendment_note`` is the optional per-slip reason, joined into the summary's
    # single ``fileramendmentnote`` at amendment assembly. Both are operator-set and
    # preserved across a recompute (compute never writes them, like box 52).
    report_type_code: str = "O"
    amendment_note: str | None = None

    @field_validator("report_type_code")
    @classmethod
    def _report_type_valid(cls, value: str) -> str:
        # slipDataType (the CRA T4 XML schema) permits O/A/C (M is out of
        # scope for T4 amendments); reject anything else at construction.
        if value not in ("O", "A", "C"):
            raise ValueError("report type code must be 'O', 'A', or 'C'")
        return value

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> T4Slip:
        """Build a :class:`T4Slip` from a ``t4_slip`` result row."""
        return cls(**dict(row))


# The T4 slip money columns written to / read from ``t4_slip``, in a fixed order.
# Excludes ``id``/``tax_year``/``employee_id``; matches the :class:`T4Slip` box
# fields one-for-one so the service's upsert and projection never drift.
T4_SLIP_BOX_FIELDS: tuple[str, ...] = (
    "box_14_employment_income",
    "box_16_employee_cpp",
    "box_16a_employee_cpp2",
    "box_17_employee_qpp",
    "box_17a_employee_qpp2",
    "box_18_employee_ei",
    "box_20_rpp",
    "box_22_income_tax",
    "box_24_ei_insurable",
    "box_26_cpp_pensionable",
    "box_44_union_dues",
    "box_46_charitable_donations",
    "box_55_qpip_premiums",
    "box_56_qpip_insurable",
    "box_52_pension_adjustment",
)

# Box fields the operator supplies directly (not recomputed from pay lines). The
# year-end refresh preserves these across a recompute — it never overwrites them
# from the (zero) computed value. Box 52 (pension adjustment) is administrator-
# supplied (RC4120 + T4084); see :func:`payette.services.yearend._upsert_slip`.
T4_SLIP_OPERATOR_BOX_FIELDS: tuple[str, ...] = ("box_52_pension_adjustment",)


class T4Summary(BaseModel):
    """The T4 Summary for one tax year — totals across all slips (RC4120).

    Aggregates every slip's boxes plus the employer's CPP/CPP2/EI portions (the
    employer amounts are computed in the remittance/pay-run path). The
    model is frozen; all money is :class:`~decimal.Decimal`.

    The employer-portion boxes follow RC4120: **27** employer's CPP, **27A**
    employer's second CPP (CPP2), **19** employer's EI premiums.
    :attr:`total_reported_deductions` is Summary box **80** (total deductions
    reported) — the sum of the employee CPP/CPP2/EI and income tax plus the three
    employer portions; for a year of native runs it reconciles with the total the
    remittance tracker computed.

    Attributes:
        tax_year: The calendar tax year.
        slip_count: Number of T4 slips in the summary.
        total_employment_income: Σ box 14.
        total_employee_cpp: Σ box 16.
        total_employee_cpp2: Σ box 16A.
        total_employee_ei: Σ box 18.
        total_rpp: Σ box 20.
        total_income_tax: Σ box 22.
        total_ei_insurable: Σ box 24.
        total_cpp_pensionable: Σ box 26.
        total_union_dues: Σ box 44.
        total_charitable_donations: Σ box 46 (no CRA summary XML total; PDF only).
        total_pension_adjustment: Σ box 52 — Summary ``tot_padj_amt``.
        employer_cpp: Box 27 — total employer CPP contributions.
        employer_cpp2: Box 27A — total employer second CPP (CPP2) contributions.
        employer_ei: Box 19 — total employer EI premiums.
        total_reported_deductions: Box 80 — total deductions reported.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    slip_count: int = 0

    total_employment_income: Decimal = Decimal("0")
    total_employee_cpp: Decimal = Decimal("0")
    total_employee_cpp2: Decimal = Decimal("0")
    total_employee_ei: Decimal = Decimal("0")
    total_rpp: Decimal = Decimal("0")
    total_income_tax: Decimal = Decimal("0")
    total_ei_insurable: Decimal = Decimal("0")
    total_cpp_pensionable: Decimal = Decimal("0")
    total_union_dues: Decimal = Decimal("0")
    total_charitable_donations: Decimal = Decimal("0")
    total_pension_adjustment: Decimal = Decimal("0")

    employer_cpp: Decimal = Decimal("0")
    employer_cpp2: Decimal = Decimal("0")
    employer_ei: Decimal = Decimal("0")

    total_reported_deductions: Decimal = Decimal("0")

    @classmethod
    def from_slips(
        cls,
        tax_year: int,
        slips: Iterable[T4Slip],
        *,
        employer_cpp: Decimal,
        employer_cpp2: Decimal,
        employer_ei: Decimal,
    ) -> T4Summary:
        """Total a tax year's slips and employer portions into a :class:`T4Summary`.

        Sums every box across ``slips`` in :class:`~decimal.Decimal` (never via
        SQL ``SUM`` on TEXT money) and folds in the employer CPP/CPP2/EI
        portions (which are aggregated from ``pay_line`` by the caller). Box 80
        (:attr:`total_reported_deductions`) is derived per RC4120.

        Args:
            tax_year: The calendar tax year.
            slips: The tax year's T4 slips.
            employer_cpp: Total employer CPP (box 27).
            employer_cpp2: Total employer second CPP / CPP2 (box 27A).
            employer_ei: Total employer EI premiums (box 19).

        Returns:
            The aggregate :class:`T4Summary`.
        """
        count = 0
        totals = {field: Decimal("0") for field in T4_SLIP_BOX_FIELDS}
        for slip in slips:
            count += 1
            for field in T4_SLIP_BOX_FIELDS:
                totals[field] += getattr(slip, field)

        total_reported = (
            totals["box_16_employee_cpp"]
            + totals["box_16a_employee_cpp2"]
            + totals["box_18_employee_ei"]
            + totals["box_22_income_tax"]
            + employer_cpp
            + employer_cpp2
            + employer_ei
        )
        return cls(
            tax_year=tax_year,
            slip_count=count,
            total_employment_income=totals["box_14_employment_income"],
            total_employee_cpp=totals["box_16_employee_cpp"],
            total_employee_cpp2=totals["box_16a_employee_cpp2"],
            total_employee_ei=totals["box_18_employee_ei"],
            total_rpp=totals["box_20_rpp"],
            total_income_tax=totals["box_22_income_tax"],
            total_ei_insurable=totals["box_24_ei_insurable"],
            total_cpp_pensionable=totals["box_26_cpp_pensionable"],
            total_union_dues=totals["box_44_union_dues"],
            total_charitable_donations=totals["box_46_charitable_donations"],
            total_pension_adjustment=totals["box_52_pension_adjustment"],
            employer_cpp=employer_cpp,
            employer_cpp2=employer_cpp2,
            employer_ei=employer_ei,
            total_reported_deductions=total_reported,
        )
