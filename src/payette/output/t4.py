# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""T4 slip and T4 Summary value objects + facsimile rendering.

Defines the validated value objects a year-end T4 is assembled into —
:class:`T4SlipData` (one employee's slip) and :class:`T4SummaryData` (the T4
Summary) — and the **facsimile fallback** renderers that draw them.

The facsimile is **coordinate-drawn** (:mod:`payette.output.facsimile_render`):
the CRA form's chrome and labels are baked into ``assets/facsimile/t4.json`` /
``t4_summary.json`` and the computed values are overlaid at the form's field
rectangles, using the SAME value→field maps the fill path consumes
(:func:`payette.output.layouts.t4_fill.t4_instance` /
:func:`payette.output.layouts.t4sum_fill.t4_summary_instance`). This module's
:func:`render_t4_slips` / :func:`render_t4_summary` are the **fallback** the
year-end service uses when the operator has not supplied the official CRA
fillable PDF for the fill path (:mod:`payette.output.form_fill`); the two paths
therefore carry identical figures. The machine-readable filing is the CRA XML
(built separately and **frozen** — this module never touches it).

Design
------
Rendering is **pure** — logic lives in ``output/``: the
functions take validated value objects and write a PDF; they read no database and
touch no Qt widgets. All monetary values are :class:`~decimal.Decimal`;
no float enters a render path. Every rendered value already exists on the data
object — nothing is recomputed. Unlike a paystub, which keeps the SIN
off it, a T4 slip legitimately shows the employee's SIN in box 12 — the T4 is
one of the specific artifacts the SIN belongs on. Banking details never appear.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from payette.output.facsimile_render import load_layout, render_facsimile
from payette.output.t4_xml import OtherInfo


class T4SlipData(BaseModel):
    """Everything needed to render one employee's T4 slip for one tax year.

    Assembled by the year-end service from the employer, employee, and the
    computed :class:`~payette.models.t4.T4Slip` boxes. The SIN is included (box 12)
    — a T4 is a permitted destination for it. Frozen; box amounts are
    :class:`~decimal.Decimal`.

    Attributes:
        tax_year: The calendar tax year the slip covers.
        employer_name: The employer's operating or legal name.
        employer_account: The employer's CRA payroll account (BN/RP), if set.
        employer_address_lines: Employer address lines (already formatted).
        employee_name: The employee's full name.
        employee_first_name: The employee's given name (box for first name).
        employee_last_name: The employee's surname.
        employee_sin: The employee's SIN (box 12); shown grouped ``NNN NNN NNN``.
        employee_address_lines: Employee address lines (already formatted).
        province_of_employment: Province of employment (box 10).
        dental_benefit_code: Box 45 employer-offered dental-benefit code, if set.
        employment_code: Box 29 employment code, if set.
        box_28_cpp_exempt: Box 28 — full-year CPP/QPP exemption indicator.
        box_28_ei_exempt: Box 28 — full-year EI exemption indicator.
        box_50_rpp_dpsp_registration_number: Box 50 (7-digit registration number),
            or ``None`` when no RPP/PA is reported.
        box_14_employment_income: Box 14.
        box_16_employee_cpp: Box 16.
        box_16a_employee_cpp2: Box 16A.
        box_17_employee_qpp: Box 17 (Quebec QPP); shown only on a QC slip.
        box_17a_employee_qpp2: Box 17A (Quebec QPP2); shown only on a QC slip.
        box_18_employee_ei: Box 18.
        box_20_rpp: Box 20.
        box_22_income_tax: Box 22.
        box_24_ei_insurable: Box 24.
        box_26_cpp_pensionable: Box 26.
        box_44_union_dues: Box 44.
        box_46_charitable_donations: Box 46.
        box_55_qpip_premiums: Box 55 (Quebec QPIP premiums); shown only on a QC slip.
        box_56_qpip_insurable: Box 56 (Quebec QPIP insurable earnings); QC only.
        box_52_pension_adjustment: Box 52 (pension adjustment).
        other_information: Other Information (taxable-benefit) code/amount pairs.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    employer_name: str
    employer_account: str | None = None
    employer_address_lines: list[str] = []

    employee_name: str
    employee_first_name: str
    employee_last_name: str
    employee_sin: str
    employee_address_lines: list[str] = []
    province_of_employment: str
    dental_benefit_code: int | None = None
    employment_code: int | None = None
    box_28_cpp_exempt: bool = False
    box_28_ei_exempt: bool = False
    box_50_rpp_dpsp_registration_number: str | None = None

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

    # Other Information (taxable-benefit) codes for this slip, as
    # (code, amount) pairs; rendered in the slip's Other Information area. The
    # amounts are also included in box 14 (T4130), so this is a breakdown, not an
    # addition.
    other_information: list[OtherInfo] = []


class T4SummaryData(BaseModel):
    """Everything needed to render the T4 Summary for one tax year.

    Assembled from the employer profile and the computed
    :class:`~payette.models.t4.T4Summary`. Frozen; all money is
    :class:`~decimal.Decimal`.

    Attributes:
        tax_year: The calendar tax year.
        employer_name: The employer's operating or legal name.
        employer_account: The employer's CRA payroll account (BN/RP), if set.
        employer_address_lines: Employer address lines (already formatted).
        proprietor_sins: Proprietor/partner SIN(s) for an unincorporated employer
            (T4 Summary ``PPRTR_SIN``); empty for a corporation.
        slip_count: Number of T4 slips filed.
        total_employment_income: Summary box 14.
        total_employee_cpp: Summary box 16.
        total_employee_cpp2: Summary box 16A.
        total_employee_ei: Summary box 18.
        total_rpp: Summary box 20.
        total_income_tax: Summary box 22.
        total_ei_insurable: Summary box 24.
        total_cpp_pensionable: Summary box 26.
        total_union_dues: Summary box 44.
        total_charitable_donations: Summary box 46.
        total_pension_adjustment: Summary box 52 (tot_padj_amt).
        employer_cpp: Summary box 27.
        employer_cpp2: Summary box 27A.
        employer_ei: Summary box 19.
        total_reported_deductions: Summary box 80.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    employer_name: str
    employer_account: str | None = None
    employer_address_lines: list[str] = []
    proprietor_sins: list[str] = []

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


def render_t4_slips(slips: list[T4SlipData], out_path: Path | str) -> Path:
    """Render a tax year's T4 slips to one PDF, one page per employee (facsimile).

    Coordinate-draws the CRA T4 slip facsimile (``assets/facsimile/t4.json``) and
    overlays each employee's boxes via the shared fill map
    (:func:`payette.output.layouts.t4_fill.t4_instance`) — the fallback the
    year-end service uses when no official CRA fillable PDF is configured.

    Args:
        slips: The per-employee slip data, in the order pages appear.
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.

    Raises:
        ValueError: If ``slips`` is empty (nothing to render).
    """
    if not slips:
        raise ValueError("No T4 slips to render")

    # Local import avoids a module-load cycle: ``t4_fill`` imports ``T4SlipData``
    # from this module.
    from payette.output.layouts.t4_fill import t4_instance

    return render_facsimile(load_layout("t4"), [t4_instance(slip) for slip in slips], out_path)


def render_t4_summary(summary: T4SummaryData, out_path: Path | str) -> Path:
    """Render the T4 Summary for a tax year to a one-page PDF (facsimile).

    Coordinate-draws the CRA *T4SUM — Summary of Remuneration Paid* facsimile
    (``assets/facsimile/t4_summary.json``) and overlays the assembled totals via
    the shared fill map (:func:`payette.output.layouts.t4sum_fill.t4_summary_instance`)
    — the fallback for the fill path. Renders stored totals only; nothing is
    recomputed.

    Args:
        summary: The assembled summary data.
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.
    """
    # Local import avoids a module-load cycle: ``t4sum_fill`` imports
    # ``T4SummaryData`` from this module.
    from payette.output.layouts.t4sum_fill import t4_summary_instance

    return render_facsimile(load_layout("t4_summary"), [t4_summary_instance(summary)], out_path)
