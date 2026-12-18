# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""RL-1 (Relevé 1) year-end assembly — the Quebec parallel to the T4.

Assembles a tax year's **RL-1 slips** and the **RL-1 Sommaire** from the SAME
stored data that backs the CRA T4: the persisted Quebec T4 slips
(:func:`payette.services.yearend.refresh_t4_slips`) plus the year's finalized
Quebec pay lines. Only an employee whose **province of employment is Quebec**
gets an RL-1; the RL-1 is filed with **Revenu Québec** *in addition to* the T4.

Box mapping (RL-1.G-V; see :mod:`payette.models.rl1` for the full citation list)
maps each RL-1 box from the stored QC T4 slip / pay-line figures — nothing is
recomputed here. Box **E** (Québec income tax) is the QC employee's
**provincial** income tax, read from the stored QC pay lines: the T4 box-22 fix
keeps a Quebec slip's box 22 to federal tax only, so the Quebec
provincial tax lives on the RL-1 (box E) and nowhere on the T4. Boxes **V**/**W**
are the ``housing_board_lodging`` / ``automobile`` taxable-benefit totals.

Refuse-to-file guards (mirroring the T4 filing guards): the assembly
refuses to build an RL-1 whose box A (employment income) is absent/zero while the
employee has Quebec earnings, or whose SIN is missing — a clear
:class:`Rl1FilingError` rather than a schema-shaped-but-wrong slip.

The SIN legitimately appears on the RL-1 and never in a log call here.
The app only writes the file; the operator uploads it to Revenu Québec.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

from payette.db import connect, fetch_all
from payette.engine.interface import QUEBEC, AnnualMaximums
from payette.formatting import decimal_from_text
from payette.logging import get_logger
from payette.models.employee import Employee
from payette.models.rl1 import RL1_SLIP_TYPE_BY_T4, RL1Slip, RL1Summary
from payette.models.t4 import T4Slip
from payette.output.facsimile_render import load_layout, render_facsimile
from payette.output.form_fill import write_filled
from payette.output.form_templates import FORM_RL1, FORM_RL1_SUMMARY, resolve_template
from payette.output.layouts.rl1_fill import rl1_instance
from payette.output.layouts.rlz_summary_fill import rlz_summary_instance
from payette.output.rl1_pdf import render_rl1_pdf
from payette.output.rl1_xml import RL1Return, render_rl1_xml
from payette.services.employee_service import get_employee
from payette.services.employer_service import get_employer
from payette.services.yearend import NoEmployerProfileError, refresh_t4_slips

_logger = get_logger("payette.output.rl1")


class Rl1OutputError(Exception):
    """Base class for RL-1 output/assembly errors."""


class NoQuebecSlipsError(Rl1OutputError):
    """Raised when RL-1 output is requested for a year with no Quebec slips.

    The RL-1 is a Quebec-only artifact: only an employee with a Quebec province
    of employment gets one. With no QC slip for the year there is nothing to file.
    """


class Rl1FilingError(Rl1OutputError):
    """Raised when a slip fails an RL-1 refuse-to-file guard.

    Fires when box A (employment income) is absent/zero while the employee has
    Quebec earnings, or when the employee SIN is missing. Names the employee
    number only — never a SIN.
    """


# Per-QC-employee pay-line aggregates the RL-1 needs beyond the stored T4 boxes:
# the Quebec provincial income tax (box E), the employer QPIP (summary), and the
# gross+bonus earnings (the box-A refuse-to-file guard). Money is summed in
# Python with Decimal (never SQL SUM on TEXT money).
_QC_LINE_QUERY = (
    "SELECT pl.employee_id, pl.provincial_tax, pl.employer_qpip, pl.gross, pl.bonus "
    "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
    "WHERE pr.status = 'finalized' AND pr.pay_date >= ? AND pr.pay_date <= ? "
    "AND pl.province_of_employment = ? "
    "ORDER BY pl.employee_id ASC"
)

# QC taxable benefits → RL-1 box V (meals and lodging) / box W (motor vehicle).
_QC_BENEFIT_QUERY = (
    "SELECT pl.employee_id, pb.benefit_type, pb.amount "
    "FROM pay_benefit pb "
    "JOIN pay_line pl ON pb.pay_line_id = pl.id "
    "JOIN pay_run pr ON pl.pay_run_id = pr.id "
    "WHERE pr.status = 'finalized' AND pr.pay_date >= ? AND pr.pay_date <= ? "
    "AND pl.province_of_employment = ? "
    "ORDER BY pl.employee_id ASC"
)


class _QcLineTotals:
    """Per-QC-employee pay-line aggregates for the RL-1 (box E, employer QPIP, guard)."""

    __slots__ = ("earnings", "employer_qpip", "provincial_tax")

    def __init__(self) -> None:
        self.provincial_tax = Decimal("0")  # RL-1 box E
        self.employer_qpip = Decimal("0")  # RL-1 Sommaire employer QPIP
        self.earnings = Decimal("0")  # gross + bonus, for the box-A guard


def _qc_line_totals(conn: sqlite3.Connection, tax_year: int) -> dict[int, _QcLineTotals]:
    """Aggregate the QC pay-line figures the RL-1 needs, keyed by employee id."""
    rows = fetch_all(conn, _QC_LINE_QUERY, (f"{tax_year}-01-01", f"{tax_year}-12-31", QUEBEC))
    totals: dict[int, _QcLineTotals] = {}
    for row in rows:
        entry = totals.setdefault(int(row["employee_id"]), _QcLineTotals())
        entry.provincial_tax += decimal_from_text(row["provincial_tax"])
        entry.employer_qpip += decimal_from_text(row["employer_qpip"])
        entry.earnings += decimal_from_text(row["gross"]) + decimal_from_text(row["bonus"])
    return totals


def _qc_benefit_totals(conn: sqlite3.Connection, tax_year: int) -> dict[int, dict[str, Decimal]]:
    """Sum each QC employee's taxable benefits by type (RL-1 box V / box W)."""
    rows = fetch_all(conn, _QC_BENEFIT_QUERY, (f"{tax_year}-01-01", f"{tax_year}-12-31", QUEBEC))
    totals: dict[int, dict[str, Decimal]] = {}
    for row in rows:
        by_type = totals.setdefault(int(row["employee_id"]), {})
        benefit_type = str(row["benefit_type"])
        by_type[benefit_type] = by_type.get(benefit_type, Decimal("0")) + decimal_from_text(
            row["amount"]
        )
    return totals


def _employee_address(employee: Employee) -> tuple[str | None, str | None, str | None]:
    """Return the RL-1 slip's ``(line1, city, province_code)`` address parts."""
    province = (employee.province or "").strip().upper() or None
    if province is not None and len(province) != 2:
        province = None
    return employee.address_line1, employee.city, province


def _build_rl1_slip(
    slip: T4Slip,
    employee: Employee,
    line_totals: _QcLineTotals,
    benefits: dict[str, Decimal],
) -> RL1Slip:
    """Build one :class:`RL1Slip` from a stored QC T4 slip + its pay-line figures.

    Applies the refuse-to-file guards: a missing SIN, or box A
    (employment income) absent/zero while the employee has Quebec earnings, is
    refused with a value-free :class:`Rl1FilingError` (employee number only).
    """
    if not employee.sin:
        raise Rl1FilingError(
            f"Employee {employee.employee_number} has no SIN; the RL-1 cannot be filed "
            "without it — set the SIN on the employee profile"
        )
    box_a = slip.box_14_employment_income
    if box_a <= 0 and line_totals.earnings > 0:
        raise Rl1FilingError(
            f"Employee {employee.employee_number} has Quebec earnings but RL-1 box A "
            "(employment income) is zero; correct the pay data before filing the RL-1"
        )
    address_line1, city, province_code = _employee_address(employee)
    return RL1Slip(
        slip_type_code=RL1_SLIP_TYPE_BY_T4[slip.report_type_code],
        last_name=employee.last_name,
        first_name=employee.first_name or None,
        sin=employee.sin,
        address_line1=address_line1,
        city=city,
        province_code=province_code,
        postal_code=employee.postal_code,
        box_a_employment_income=box_a,
        box_ba_qpp_contribution=slip.box_17_employee_qpp,
        box_bb_qpp2_contribution=slip.box_17a_employee_qpp2,
        box_c_ei_premium=slip.box_18_employee_ei,
        box_d_rpp_contribution=slip.box_20_rpp,
        box_e_quebec_income_tax=line_totals.provincial_tax,
        box_f_union_dues=slip.box_44_union_dues,
        box_g_qpp_pensionable_salary=slip.box_26_cpp_pensionable,
        box_h_qpip_premium=slip.box_55_qpip_premiums,
        box_i_qpip_eligible_salary=slip.box_56_qpip_insurable,
        box_n_charitable_donations=slip.box_46_charitable_donations,
        box_v_meals_lodging=benefits.get("housing_board_lodging", Decimal("0")),
        box_w_motor_vehicle=benefits.get("automobile", Decimal("0")),
    )


def assemble_rl1(
    tax_year: int,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> RL1Return:
    """Recompute a year's slips and assemble the RL-1 slips + Sommaire.

    Refreshes/persists the T4 slips (:func:`refresh_t4_slips`), keeps only the
    Quebec ones, and builds an :class:`~payette.output.rl1_xml.RL1Return` — one
    RL-1 slip per Quebec employee plus the RL-1 Sommaire — from the stored QC T4
    boxes and the year's QC pay-line figures (box E, boxes V/W, and the summary's
    employer QPIP). Refuse-to-file guards fire on a missing SIN / a zero box A
    with Quebec earnings.

    Args:
        tax_year: The calendar tax year.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled :class:`~payette.output.rl1_xml.RL1Return`.

    Raises:
        NoEmployerProfileError: If the employer profile is not saved.
        NoQuebecSlipsError: If the year has no Quebec slips.
        Rl1FilingError: If a slip fails an RL-1 refuse-to-file guard.
        MaximumsUnavailableError: If the year's CRA edition/data is unavailable.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError("Save the employer profile before generating the RL-1")

    slips, _summary = refresh_t4_slips(tax_year, maximums=maximums, db_path=db_path)
    qc_slips = [slip for slip in slips if slip.province_of_employment == QUEBEC]
    if not qc_slips:
        raise NoQuebecSlipsError(
            f"No Quebec slips for {tax_year}; the RL-1 is filed only for a Quebec employee"
        )

    with connect(db_path) as conn:
        line_totals = _qc_line_totals(conn, tax_year)
        benefit_totals = _qc_benefit_totals(conn, tax_year)

    rl1_slips: list[RL1Slip] = []
    total_qc_tax = Decimal("0")
    qpp_employee = Decimal("0")
    qpp2_employee = Decimal("0")
    qpip_employee = Decimal("0")
    qpip_employer = Decimal("0")
    for slip in qc_slips:
        employee = get_employee(slip.employee_id, db_path=db_path)
        if employee is None:  # pragma: no cover - a slip always has an employee
            raise Rl1OutputError(f"RL-1 slip references unknown employee {slip.employee_id}")
        totals = line_totals.get(slip.employee_id, _QcLineTotals())
        benefits = benefit_totals.get(slip.employee_id, {})
        rl1_slip = _build_rl1_slip(slip, employee, totals, benefits)
        rl1_slips.append(rl1_slip)
        total_qc_tax += rl1_slip.box_e_quebec_income_tax
        qpp_employee += rl1_slip.box_ba_qpp_contribution
        qpp2_employee += rl1_slip.box_bb_qpp2_contribution
        qpip_employee += rl1_slip.box_h_qpip_premium
        qpip_employer += totals.employer_qpip

    summary = RL1Summary(
        tax_year=tax_year,
        slip_count=len(rl1_slips),
        total_quebec_income_tax=total_qc_tax,
        # QPP/QPP2 are employer-matched: the employer contribution equals the
        # employee's (RLZ-1.S.G). QPIP employer is summed from the QC pay lines.
        qpp_employee=qpp_employee,
        qpp_employer=qpp_employee,
        qpp2_employee=qpp2_employee,
        qpp2_employer=qpp2_employee,
        qpip_employee=qpip_employee,
        qpip_employer=qpip_employer,
        # FSS / labour-standards / WSDRF employer contributions are DEFERRED
        # (Quebec remittances) — left at their 0 defaults.
    )
    return RL1Return(slips=rl1_slips, summary=summary)


def generate_rl1_xml(
    tax_year: int,
    out_path: Path | str,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and write a year's RL-1 slips + Sommaire XML. Runs on a worker.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.xml`` path.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written XML path.
    """
    return_data = assemble_rl1(tax_year, maximums=maximums, db_path=db_path)
    path = render_rl1_xml(return_data, out_path)
    _logger.info("rl1_xml_generated", tax_year=tax_year, slip_count=len(return_data.slips))
    return path


def _operator_templates_dir(db_path: Path | str | None) -> str | None:
    """Return the operator's configured fillable-form-templates dir, if any.

    Lazy settings-service import (this module is imported during package setup).
    """
    from payette.services.settings_service import load_app_settings

    return load_app_settings(db_path=db_path).form_templates_dir


def generate_rl1_pdf(
    tax_year: int,
    out_path: Path | str,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a year's RL-1 slips + Sommaire PDF. Runs on a worker.

    The human/employee copy of the RL-1. Primary path: fill the
    operator's **official Revenu Québec RL-1 fillable PDF** (one per Quebec
    employee, merged). When no template is configured/found, fall back to the
    facsimile (:func:`payette.output.rl1_pdf.render_rl1_pdf`). Either
    way it renders the SAME assembled :class:`~payette.output.rl1_xml.RL1Return`
    that backs the XML filing — nothing is recomputed. The XML remains
    the machine filing; this is the copy handed to the employee.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.pdf`` path.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.
    """
    return_data = assemble_rl1(tax_year, maximums=maximums, db_path=db_path)
    # Both the fill path and the facsimile fallback need the employer identity for
    # the RL-1 payer boxes (it lives on the employer profile, not the slip).
    employer = get_employer(db_path=db_path)
    name = (employer.operating_name or employer.legal_name) if employer else ""
    template = resolve_template(
        FORM_RL1, tax_year=tax_year, templates_dir=_operator_templates_dir(db_path)
    )
    if template is not None:
        instances = [
            rl1_instance(
                slip,
                employer_name=name,
                employer_line1=employer.address_line1 if employer else None,
                employer_city=employer.city if employer else None,
                employer_province=employer.province if employer else None,
                employer_postal=employer.postal_code if employer else None,
            )
            for slip in return_data.slips
        ]
        path = write_filled(template, instances, out_path, strip_xfa=False)
        mode = "fill"
    else:
        path = render_rl1_pdf(
            return_data,
            out_path,
            employer_name=name,
            employer_line1=employer.address_line1 if employer else None,
            employer_city=employer.city if employer else None,
            employer_province=employer.province if employer else None,
            employer_postal=employer.postal_code if employer else None,
        )
        mode = "facsimile"
    _logger.info(
        "rl1_pdf_generated", tax_year=tax_year, slip_count=len(return_data.slips), mode=mode
    )
    return path


def generate_rl1_summary_pdf(
    tax_year: int,
    out_path: Path | str,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a year's RL-1 Sommaire (RLZ-1.S) PDF. Runs on a worker.

    The Quebec parallel to the T4 Summary: the year's **RL-1 Sommaire** — employer
    identity, the online-slip count, and the line-17 annual totals (QPP, QPIP,
    Québec income tax, FSS, grand total). Primary path: fill the
    operator's **official Revenu Québec RLZ-1.S fillable PDF**; when no template is
    configured/found, fall back to the facsimile
    (:func:`payette.output.facsimile_render.render_facsimile` over the baked
    ``rl1_summary`` layout). Either way it renders the SAME assembled
    :class:`~payette.output.rl1_xml.RL1Return` summary that backs the RL-1 XML —
    nothing is recomputed. The per-period grid and the FSS /
    labour-standards / WSDRF employer contributions are deferred.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.pdf`` path.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.

    Raises:
        NoEmployerProfileError: If the employer profile is not saved.
        NoQuebecSlipsError: If the year has no Quebec slips.
        Rl1FilingError: If a slip fails an RL-1 refuse-to-file guard.
        MaximumsUnavailableError: If the year's CRA edition/data is unavailable.
    """
    return_data = assemble_rl1(tax_year, maximums=maximums, db_path=db_path)
    # The employer identity for the RLZ-1.S payer boxes lives on the employer
    # profile, not the summary (as with the RL-1 slip's payer boxes).
    employer = get_employer(db_path=db_path)
    name = (employer.operating_name or employer.legal_name) if employer else ""
    instance = rlz_summary_instance(
        return_data.summary,
        employer_name=name,
        employer_line1=employer.address_line1 if employer else None,
        employer_city=employer.city if employer else None,
        employer_postal=employer.postal_code if employer else None,
    )
    template = resolve_template(
        FORM_RL1_SUMMARY, tax_year=tax_year, templates_dir=_operator_templates_dir(db_path)
    )
    if template is not None:
        path = write_filled(template, [instance], out_path, strip_xfa=False)
        mode = "fill"
    else:
        path = render_facsimile(load_layout("rl1_summary"), [instance], out_path)
        mode = "facsimile"
    _logger.info("rl1_summary_pdf_generated", tax_year=tax_year, mode=mode)
    return path
