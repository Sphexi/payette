# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Year-end T4 slip and T4 Summary computation, storage, and reconciliation.

Aggregates a tax year's **finalized** pay lines — native runs *and* imported
(transcribed historical) entries both feed the T4 — into one
:class:`~payette.models.t4.T4Slip` per employee, persists them to the
``t4_slip`` table, and totals them (plus the employer CPP/CPP2/EI portions) into
a :class:`~payette.models.t4.T4Summary`. The box mapping is confirmed against CRA
**RC4120**; box 24 is capped at the year's EI maximum insurable earnings and box
26 at the **YAMPE** (additional maximum pensionable earnings — RC4120 Rev.25, not
the YMPE first ceiling), which come edition-pinned through the calculation
boundary (:func:`payette.engine.interface.annual_maximums`) — never invented.

Which lines count
-----------------
The same rule the YTD path uses (:func:`payette.services.payruns.ytd_line_totals`):
every ``pay_line`` on a **finalized** ``pay_run`` with a pay date in the tax
year, of either origin. Draft runs and draft imported batches are excluded so an
in-progress import can never leak into a filed slip.

Money is summed in Python with :class:`~decimal.Decimal` (never via SQL ``SUM``
on the TEXT money columns). The SIN needed for the slip/XML is read from
the ``employee`` row by the output layer, not here.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from payette.db import connect, execute, fetch_all, fetch_one
from payette.engine.editions import NoEditionError, resolve
from payette.engine.interface import QUEBEC, AnnualMaximums, EngineError, annual_maximums
from payette.formatting import address_lines, decimal_from_text, employee_address_lines
from payette.logging import get_logger
from payette.models.employee import BLANK_BOX14_CODES, EMPLOYMENT_CODES, Employee
from payette.models.employer import Employer
from payette.models.t4 import (
    T4_SLIP_BOX_FIELDS,
    T4_SLIP_OPERATOR_BOX_FIELDS,
    T4Slip,
    T4Summary,
)
from payette.output.form_fill import write_filled
from payette.output.form_templates import FORM_T4, FORM_T4_SUMMARY, resolve_template
from payette.output.layouts.t4_fill import t4_instance
from payette.output.layouts.t4sum_fill import t4_summary_instance
from payette.output.t4 import (
    T4SlipData,
    T4SummaryData,
    render_t4_slips,
    render_t4_summary,
)
from payette.output.t4_xml import (
    OtherInfo,
    T4XmlReturn,
    T4XmlSlip,
    T4XmlSummary,
    T4XmlTransmitter,
    chunk_other_information,
    overflow_slip,
    render_t4_xml,
)
from payette.services.employee_service import get_employee
from payette.services.employer_service import get_employer

_logger = get_logger("payette.services.yearend")


class YearEndServiceError(Exception):
    """Base class for year-end (T4) service errors."""


class NoEmployerProfileError(YearEndServiceError):
    """Raised when T4 output is requested before the employer profile is saved.

    A T4 slip and the T4 Summary both carry the employer's identity (name and
    payroll account); there is nothing to put on them until the profile exists.
    """


class NoSlipsError(YearEndServiceError):
    """Raised when T4 output is requested for a year with no reportable slips."""


class MissingT4FilingInfoError(YearEndServiceError):
    """Raised when the employer profile lacks fields the CRA T4 XML requires.

    The T619 transmitter and T4 Summary need the employer's payroll (RP) account,
    a contact name, a 10-digit contact phone, and a contact email in the exact
    shapes the CRA schema mandates. This names the missing/invalid field so the
    operator can fix the employer profile; it never echoes a SIN or banking value.
    """


class T4ExemptionInconsistencyError(YearEndServiceError):
    """Raised when a full-year exempt flag contradicts the reported contributions.

    RC4120 box 28: leave the CPP/QPP (or EI) exempt indicator blank if any amount
    greater than ``0`` was reported in box 16/17/26 (or box 18/24). If an employee
    is flagged CPP- or EI-exempt for the whole year yet has CPP or EI withheld on a
    finalized line, the slip cannot be both — refuse rather than emit a
    schema-valid-but-non-compliant slip. Names the employee number only,
    never a SIN.
    """


class T4EmploymentCodeInconsistencyError(YearEndServiceError):
    """Raised when a box-29 employment code contradicts the reported box 14.

    RC4120 box 29: codes 11 (placement/agency), 12 (taxi & passenger-vehicle
    drivers), 13 (barbers/hairdressers), and 17 (self-employed fishers) require
    box 14 (employment income) to be **blank** — the remuneration is reported via
    Other Information / a different box, not box 14. If such a code is set yet the
    slip still reports box-14 income (e.g. a box-14 taxable benefit rides on the
    employee), the slip cannot be both — refuse rather than emit a
    schema-valid-but-non-compliant slip. Names the employee number only,
    never a SIN.
    """


class T4PswIncomeError(YearEndServiceError):
    """Raised when a slip's eligible PSW income (code 96) exceeds its box 14.

    Code 96 is a portion of box 14, so a recompute that shrinks box 14 below the
    stored amount leaves an invalid slip; filing is refused until the operator
    corrects the amount. Names the employee number only.
    """


class T4FisherInfoError(YearEndServiceError):
    """Raised when a self-employed fisher's Other Information is incomplete.

    RC4120 (box 29 code 17 / "Self-employed fishing income"): a fisher slip
    reports gross income (Other Information code 78) plus either the net
    partnership amount (code 79, a type-1 fisher) or the shareperson amount
    (code 80, a type-2 fisher). This refuses when the employment code and the
    fisher fields disagree — code 17 without a gross amount, a gross amount
    without a fisher type, or fisher fields on a non-fisher slip — so a fisher
    filing is never emitted half-complete. Names the employee number only.
    """


class T4QuebecInconsistencyError(YearEndServiceError):
    """Raised when a slip's Quebec boxes contradict the CPP/QPP rules.

    RC4120 / t4.xsd: CPP (box 16) and QPP (box 17) are **mutually exclusive** on one
    slip — a slip reports one or the other, never both. QPIP (boxes 55/56) is a
    Quebec-only program, so it must not appear on a non-Quebec slip. This refuses to
    file a slip that reports both box 16 and box 17, or box 55/56 without a QC
    province of employment, rather than emit a schema-valid-but-non-compliant slip.
    Names the employee number only, never a SIN.
    """


class MaximumsUnavailableError(YearEndServiceError):
    """Raised when the year's CPP/EI annual maximums cannot be resolved.

    Boxes 24 (EI insurable) and 26 (CPP pensionable) are capped at the year's EI
    maximum insurable earnings / YAMPE, which are read from the CRA edition in
    effect for the tax year. If no edition covers the year, or its data is not on
    disk, the caps cannot be applied and the slips are refused rather than
    computed with a guessed maximum. The operator must download the
    edition for the tax year first.
    """


def _cpp_exempt_full_year(reason: str, cpt30_effective_date: str | None, tax_year: int) -> bool:
    """Whether a CPP/QPP exemption reason covers the WHOLE of ``tax_year`` (box 28).

    Mirrors :meth:`payette.models.employee.Employee.cpp_exempt_full_year` for the
    year-end aggregation, which reads raw rows rather than :class:`Employee` objects.
    Box 28 CPP/QPP is checked only when the employee was non-contributory for the
    entire reporting period (RC4120): ``excluded_employment``/``other`` are full-year;
    a CPT30 election is full-year only when already in effect before the year began; a
    mid-year election leaves box 28 blank (box 16 > 0). ``none``/``age`` are never
    box-28 CPP-exempt.

    Args:
        reason: The employee's ``cpp_exempt_reason``.
        cpt30_effective_date: ISO date TEXT of the CPT30 election, or ``None``.
        tax_year: The calendar tax year the T4 covers.

    Returns:
        ``True`` if box 28 CPP/QPP applies for this employee-year.
    """
    if reason in ("none", "age"):
        return False
    if reason == "cpt30_election":
        if cpt30_effective_date is None:
            return False
        return date.fromisoformat(cpt30_effective_date) <= date(tax_year, 1, 1)
    return True  # excluded_employment / other — a full-year statutory exemption.


# The finalized-pay-line projection the aggregation reads. No ``origin`` filter:
# native *and* imported finalized lines both feed the T4. ``employer_*`` are
# read for the T4 Summary's employer-portion boxes (27/27A/19).
_LINE_QUERY = (
    "SELECT pl.employee_id, pl.province_of_employment, pl.gross, pl.bonus, "
    "pl.cpp, pl.cpp2, pl.ei, pl.rpp, "
    "pl.group_rrsp, pl.union_dues, pl.charitable_donations, "
    "pl.cpp_pensionable_earnings, pl.ei_insurable_earnings, "
    "pl.qpip, pl.qpip_insurable_earnings, "
    "pl.federal_tax, pl.provincial_tax, "
    "pl.employer_cpp, pl.employer_cpp2, pl.employer_ei, "
    "e.cpp_exempt_reason, e.ei_exempt_reason, e.cpt30_effective_date, e.employment_code "
    "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
    "JOIN employee e ON pl.employee_id = e.id "
    "WHERE pr.status = 'finalized' AND pr.pay_date >= ? AND pr.pay_date <= ? "
    "ORDER BY pl.employee_id ASC, pl.province_of_employment ASC, pl.id ASC"
)


# Taxable benefits. Each finalized ``pay_benefit`` row carries the
# CRA treatment resolved at line build: the ``OtherInformation`` code, whether it
# is in box 14, and the pensionable/insurable determinations. Joined to the line
# for its (employee, province) — a benefit's amount feeds box 14 / 24 / 26 and is
# reported as an Other Information code.
_BENEFIT_QUERY = (
    "SELECT pl.employee_id, pl.province_of_employment, "
    "pb.oi_code, pb.in_box14, pb.pensionable, pb.insurable, pb.amount "
    "FROM pay_benefit pb "
    "JOIN pay_line pl ON pb.pay_line_id = pl.id "
    "JOIN pay_run pr ON pl.pay_run_id = pr.id "
    "WHERE pr.status = 'finalized' AND pr.pay_date >= ? AND pr.pay_date <= ? "
    "ORDER BY pl.employee_id ASC, pl.province_of_employment ASC, pb.oi_code ASC"
)


class _BenefitTotals:
    """Per-(employee, province) taxable-benefit contributions to the T4 boxes."""

    __slots__ = ("box14", "insurable", "pensionable")

    def __init__(self) -> None:
        self.box14 = Decimal("0")
        self.pensionable = Decimal("0")
        self.insurable = Decimal("0")


def _benefit_totals(
    conn: sqlite3.Connection, tax_year: int
) -> dict[tuple[int, str], _BenefitTotals]:
    """Sum each (employee, province)'s taxable benefits into box-14/26/24 additions.

    Reads the tax year's finalized ``pay_benefit`` rows and, per slip key, totals
    the box-14 inclusion, the pensionable portion (box-26 base), and the insurable
    portion (box-24 base). Each portion follows the treatment resolved at line
    build (T4130).
    """
    rows = fetch_all(conn, _BENEFIT_QUERY, (f"{tax_year}-01-01", f"{tax_year}-12-31"))
    totals: dict[tuple[int, str], _BenefitTotals] = {}
    for row in rows:
        key = (int(row["employee_id"]), str(row["province_of_employment"]))
        entry = totals.get(key)
        if entry is None:
            entry = _BenefitTotals()
            totals[key] = entry
        amount = decimal_from_text(row["amount"])
        if row["in_box14"]:
            entry.box14 += amount
        if row["pensionable"]:
            entry.pensionable += amount
        if row["insurable"]:
            entry.insurable += amount
    return totals


def _other_information_by_slip(
    tax_year: int, *, db_path: Path | str | None = None
) -> dict[tuple[int, str], list[OtherInfo]]:
    """Return each (employee, province) slip's Other Information code/amount pairs.

    Reads the tax year's finalized ``pay_benefit`` rows and groups them by slip key
    into a list of :class:`~payette.output.t4_xml.OtherInfo`; amounts for a repeated
    code are summed and ordered downstream by :func:`chunk_other_information`.
    """
    with connect(db_path) as conn:
        rows = fetch_all(conn, _BENEFIT_QUERY, (f"{tax_year}-01-01", f"{tax_year}-12-31"))
    grouped: dict[tuple[int, str], list[OtherInfo]] = {}
    for row in rows:
        key = (int(row["employee_id"]), str(row["province_of_employment"]))
        grouped.setdefault(key, []).append(
            OtherInfo(code=int(row["oi_code"]), amount=decimal_from_text(row["amount"]))
        )
    return grouped


def _employer_portions_by_slip(
    conn: sqlite3.Connection, tax_year: int
) -> dict[tuple[int, str], EmployerPortions]:
    """Sum the employer CPP/CPP2/EI portions per (employee, province) slip.

    The annual T4 Summary carries a single aggregate of the employer portions
    (:func:`compute_t4_slips`), but an amendment-only summary must total only the
    amended/cancelled slips. This reads the same finalized lines and groups the
    employer amounts by slip key so the amendment summary's boxes 27/27A/19 match
    exactly the slips in the submission.
    """
    rows = fetch_all(conn, _LINE_QUERY, (f"{tax_year}-01-01", f"{tax_year}-12-31"))
    totals: dict[tuple[int, str], tuple[Decimal, Decimal, Decimal]] = {}
    for row in rows:
        key = (int(row["employee_id"]), str(row["province_of_employment"]))
        cpp, cpp2, ei = totals.get(key, (Decimal("0"), Decimal("0"), Decimal("0")))
        totals[key] = (
            cpp + decimal_from_text(row["employer_cpp"]),
            cpp2 + decimal_from_text(row["employer_cpp2"]),
            ei + decimal_from_text(row["employer_ei"]),
        )
    return {
        key: EmployerPortions(employer_cpp=cpp, employer_cpp2=cpp2, employer_ei=ei)
        for key, (cpp, cpp2, ei) in totals.items()
    }


def _fisher_other_info(slip: T4Slip) -> list[OtherInfo]:
    """Return a fisher slip's Other Information pairs (codes 78/79/80, RC4120).

    A self-employed fisher (box 29 code 17) reports gross income under code 78 and
    either the net-partnership amount (code 79, ``fisher_type`` 1) or the
    shareperson amount (code 80, ``fisher_type`` 2). Codes 79/80 report "the same
    amount that you reported in box 24" (RC4120), so they are taken from the
    slip's box 24 — the reconciliation holds by construction. Returns an empty
    list when the slip carries no fisher gross income.
    """
    if slip.fisher_gross_income is None:
        return []
    items = [OtherInfo(code=78, amount=slip.fisher_gross_income)]
    # Codes 79 (type-1 net partnership) / 80 (type-2 shareperson) = box 24.
    if slip.fisher_type == 1:
        items.append(OtherInfo(code=79, amount=slip.box_24_ei_insurable))
    elif slip.fisher_type == 2:
        items.append(OtherInfo(code=80, amount=slip.box_24_ei_insurable))
    return items


def _psw_other_info(slip: T4Slip) -> list[OtherInfo]:
    """Return the slip's Other Information code 96 pair, or none when it is zero."""
    if slip.eligible_psw_income <= 0:
        return []
    return [OtherInfo(code=96, amount=slip.eligible_psw_income)]


def _guard_psw_income(employee: Employee, slip: T4Slip) -> None:
    """Refuse a slip whose code 96 amount exceeds its box 14 income."""
    if slip.eligible_psw_income > slip.box_14_employment_income:
        raise T4PswIncomeError(
            f"Employee {employee.employee_number} has eligible personal support worker "
            "income (Other Information code 96) greater than box 14 employment income; "
            "code 96 is a portion of box 14 - correct the amount on the year-end view"
        )


def _guard_employment_code(employee: Employee, slip: T4Slip) -> None:
    """Enforce the box-29 employment-code filing rules for a slip (RC4120).

    * A box-14-blank code (11/12/13/17) must not report box-14 income — refuse the
      contradiction (:class:`T4EmploymentCodeInconsistencyError`).
    * A self-employed fisher (code 17) must carry gross income (code 78) and a
      fisher type (79/80); fisher fields must not appear on a non-fisher slip —
      refuse an inconsistent/half-complete fisher filing
      (:class:`T4FisherInfoError`).
    """
    code = employee.employment_code
    if code in BLANK_BOX14_CODES and slip.box_14_employment_income > 0:
        raise T4EmploymentCodeInconsistencyError(
            f"Employee {employee.employee_number} has box-29 employment code {code} "
            f"({EMPLOYMENT_CODES[code]}), which requires box 14 to be blank, but the slip "
            "reports employment income (box 14); a box-14 taxable benefit for this worker "
            "is reported via its Other Information code, not box 14 — correct the entry"
        )
    has_fisher = slip.fisher_gross_income is not None
    if code == 17 and not has_fisher:
        raise T4FisherInfoError(
            f"Employee {employee.employee_number} is a self-employed fisher (box 29 code 17) "
            "but has no fisher gross income (Other Information code 78); enter the fisher "
            "gross income and type on the year-end view before filing"
        )
    if has_fisher and code != 17:
        raise T4FisherInfoError(
            f"Employee {employee.employee_number} has self-employed-fisher amounts but is not "
            "coded as a fisher (box 29 code 17); set the employment code or clear the amounts"
        )
    if has_fisher and slip.fisher_type not in (1, 2):
        raise T4FisherInfoError(
            f"Employee {employee.employee_number} has fisher gross income (code 78) but no "
            "fisher type; choose net partnership (code 79) or shareperson (code 80)"
        )


def _guard_quebec_boxes(employee: Employee, slip: T4Slip) -> None:
    """Enforce the CPP/QPP mutual-exclusivity and QPIP province rules.

    * CPP (box 16) and QPP (box 17) are mutually exclusive per slip — refuse a slip
      that reports both.
    * QPIP (boxes 55/56) is Quebec-only — refuse a slip that reports either on a
      non-QC province of employment.

    Raises :class:`T4QuebecInconsistencyError` (employee number only, never a SIN).
    """
    if slip.box_16_employee_cpp > 0 and slip.box_17_employee_qpp > 0:
        raise T4QuebecInconsistencyError(
            f"Employee {employee.employee_number} has both CPP (box 16) and QPP (box 17) on "
            "one slip; CPP and QPP are mutually exclusive per slip (RC4120) — correct the "
            "province of employment or the pay lines"
        )
    if (slip.box_55_qpip_premiums > 0 or slip.box_56_qpip_insurable > 0) and (
        slip.province_of_employment != QUEBEC
    ):
        raise T4QuebecInconsistencyError(
            f"Employee {employee.employee_number} reports QPIP (box 55/56) on a "
            f"non-Quebec slip ({slip.province_of_employment}); QPIP is Quebec-only — correct "
            "the province of employment or the pay lines"
        )


def _base_or_earnings(value: object, earnings: Decimal) -> Decimal:
    """Return the stored pensionable/insurable base, or ``earnings`` when unset.

    A ``NULL`` per-line ``cpp_pensionable_earnings`` / ``ei_insurable_earnings``
    means "same as gross + bonus" (RC4120 box 24/26 default); a recorded value is
    a reduced base (the non-pensionable-period exclusion).
    """
    return earnings if value is None else decimal_from_text(value)


class _SlipAccumulator:
    """Mutable per-employee running box totals used while aggregating lines."""

    __slots__ = (
        "charitable_donations",
        "cpp",
        "cpp2",
        "cpp_exempt",
        "ei",
        "ei_exempt",
        "employee_id",
        "employment_code",
        "employment_income",
        "federal_tax",
        "group_rrsp",
        "insurable_base",
        "pensionable_base",
        "province_of_employment",
        "provincial_tax",
        "qpip",
        "qpip_insurable_base",
        "rpp",
        "union_dues",
    )

    def __init__(self, employee_id: int, province_of_employment: str) -> None:
        self.employee_id = employee_id
        self.province_of_employment = province_of_employment
        # Box 29 employment code (per-employee; None = standard employment).
        self.employment_code: int | None = None
        self.employment_income = Decimal("0")
        self.cpp = Decimal("0")
        self.cpp2 = Decimal("0")
        self.ei = Decimal("0")
        self.rpp = Decimal("0")
        self.group_rrsp = Decimal("0")
        self.charitable_donations = Decimal("0")
        # Income tax is tracked federal/provincial SEPARATELY: T4 box 22
        # is federal + provincial for the 12 non-Quebec jurisdictions, but FEDERAL
        # ONLY for a Quebec slip — the Quebec provincial tax is reported on RL-1
        # box E, never on the T4 (RL-1.G / RC4120). Keeping the two apart lets the
        # slip build pick the right box-22 total and lets the RL-1 assembly read
        # the Quebec provincial tax for box E.
        self.federal_tax = Decimal("0")
        self.provincial_tax = Decimal("0")
        self.union_dues = Decimal("0")
        # Insurable/pensionable base — normally gross + bonus, but a line may carry
        # a reduced per-line base (RC4120 box-26 exclusion of non-pensionable-period
        # pay). Held separately from employment_income so the exclusion (and future
        # taxable-benefit splits) changes only the base, not box 14.
        self.insurable_base = Decimal("0")
        self.pensionable_base = Decimal("0")
        # Quebec QPIP: the employee QPIP premium (box 55) and the
        # QPIP insurable base (box 56). Only meaningful for a QC slip; a non-QC slip
        # zeroes both at slip build regardless (QPIP is Quebec-only).
        self.qpip = Decimal("0")
        self.qpip_insurable_base = Decimal("0")
        # Full-year CPP/EI exemption (T4 box 28), read from the employee row.
        self.cpp_exempt = False
        self.ei_exempt = False


class EmployerPortions(BaseModel):
    """The employer-side CPP/CPP2/EI totals for a tax year (T4 Summary boxes).

    Summed over the same finalized lines the slips are built from. Frozen; all
    :class:`~decimal.Decimal`.

    Attributes:
        employer_cpp: Total employer CPP (box 27).
        employer_cpp2: Total employer second CPP / CPP2 (box 27A).
        employer_ei: Total employer EI premiums (box 19).
    """

    model_config = ConfigDict(frozen=True)

    employer_cpp: Decimal = Decimal("0")
    employer_cpp2: Decimal = Decimal("0")
    employer_ei: Decimal = Decimal("0")


def resolve_maximums(tax_year: int, *, db_path: Path | str | None = None) -> AnnualMaximums:
    """Return the CPP/EI annual maximums for ``tax_year`` (box 24/26 caps).

    Resolves the CRA edition in effect at the tax year's end (31 December) and
    reads its annual maximums through the calculation boundary. December is used
    so a year with both a January and a July edition yields the year's final
    figures; the annual maximums are identical across a year's editions.

    Args:
        tax_year: The calendar tax year.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The year's :class:`~payette.engine.interface.AnnualMaximums`.

    Raises:
        MaximumsUnavailableError: If no edition covers the year or its CRA data is
            not available on disk.
    """
    try:
        edition = resolve(date(tax_year, 12, 31), db_path=db_path)
    except NoEditionError as exc:
        raise MaximumsUnavailableError(
            f"No CRA edition is registered for {tax_year}; download the edition so the "
            "T4 boxes 24/26 caps (EI maximum insurable earnings, YMPE) can be applied"
        ) from exc
    try:
        return annual_maximums(edition)
    except EngineError as exc:
        raise MaximumsUnavailableError(
            f"The CRA data for edition {edition.label!r} needed for the {tax_year} T4 "
            f"box 24/26 caps is unavailable: {exc}"
        ) from exc


def compute_t4_slips(
    tax_year: int,
    maximums: AnnualMaximums,
    *,
    db_path: Path | str | None = None,
) -> tuple[list[T4Slip], EmployerPortions]:
    """Aggregate ``tax_year``'s finalized lines into T4 slips (RC4120).

    Groups every finalized pay line (native + imported) paid in ``tax_year`` by
    employee and sums the boxes in :class:`~decimal.Decimal`. Box 24 is capped at
    ``maximums.ei_max_insurable`` and box 26 at ``maximums.yampe`` (the additional
    maximum pensionable earnings — RC4120 Rev.25). Box 20 excludes the group-RRSP
    portion; a full-year CPP/EI exemption forces box 26/24 to ``0`` (box 28).
    Box 52 (pension adjustment) is operator-supplied and left untouched here.
    Slips are ordered by employee id; an employee with no contributing line gets no
    slip. Also returns the employer CPP/CPP2/EI portions for the summary.

    This is the pure computation (no persistence); :func:`refresh_t4_slips`
    resolves the maximums, calls this, and stores the result.

    Args:
        tax_year: The calendar tax year to aggregate.
        maximums: The year's CPP/EI annual maximums (box 24/26 caps).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A ``(slips, employer_portions)`` tuple.
    """
    with connect(db_path) as conn:
        rows = fetch_all(conn, _LINE_QUERY, (f"{tax_year}-01-01", f"{tax_year}-12-31"))
        # Taxable-benefit contributions to box 14 / 26 / 24, read in
        # the same connection so the aggregation is a consistent snapshot.
        benefit_totals = _benefit_totals(conn, tax_year)

    # Keyed by (employee_id, province_of_employment): RC4120 requires a separate
    # T4 slip per province of employment. Employer portions are per-year.
    accumulators: dict[tuple[int, str], _SlipAccumulator] = {}
    employer_cpp = Decimal("0")
    employer_cpp2 = Decimal("0")
    employer_ei = Decimal("0")
    for row in rows:
        employee_id = int(row["employee_id"])
        province = str(row["province_of_employment"])
        key = (employee_id, province)
        acc = accumulators.get(key)
        if acc is None:
            acc = _SlipAccumulator(employee_id, province)
            accumulators[key] = acc
        # Box 29 employment code is a per-employee attribute (identical across a
        # slip's lines); recorded to drive box-14 suppression and empt_cd.
        code = row["employment_code"]
        acc.employment_code = int(code) if code is not None else None
        earnings = decimal_from_text(row["gross"]) + decimal_from_text(row["bonus"])
        # Box-14 suppression (RC4120 box 29): for codes 11/12/13/17 the worker's
        # remuneration is reported elsewhere, so it is NOT aggregated into box 14
        # — but it still feeds the EI-insurable (box 24) and CPP-pensionable (box
        # 26) bases (e.g. a fisher's insurable earnings are reported in box 24).
        if acc.employment_code not in BLANK_BOX14_CODES:
            acc.employment_income += earnings
        # Per-line pensionable/insurable base, falling back to gross + bonus when
        # not recorded (RC4120: "in many cases boxes 14 and 26 will be the same").
        acc.insurable_base += _base_or_earnings(row["ei_insurable_earnings"], earnings)
        acc.pensionable_base += _base_or_earnings(row["cpp_pensionable_earnings"], earnings)
        # Quebec QPIP. Accumulated for every line; only the QC slips
        # use it (the slip build zeroes boxes 55/56 for a non-QC province). The QPIP
        # insurable base falls back to gross + bonus when not recorded, like box 24.
        acc.qpip += decimal_from_text(row["qpip"])
        acc.qpip_insurable_base += _base_or_earnings(row["qpip_insurable_earnings"], earnings)
        acc.cpp += decimal_from_text(row["cpp"])
        acc.cpp2 += decimal_from_text(row["cpp2"])
        acc.ei += decimal_from_text(row["ei"])
        acc.rpp += decimal_from_text(row["rpp"])
        acc.group_rrsp += decimal_from_text(row["group_rrsp"])
        acc.union_dues += decimal_from_text(row["union_dues"])
        acc.charitable_donations += decimal_from_text(row["charitable_donations"])
        # Track federal and provincial income tax separately.
        acc.federal_tax += decimal_from_text(row["federal_tax"])
        acc.provincial_tax += decimal_from_text(row["provincial_tax"])
        # Full-year exemption flags are per-employee (identical across their lines).
        # Box 28 is checked only when the employee was non-contributory for the WHOLE
        # year (RC4120): a mid-year CPT30 election (box 16 > 0) leaves box 28 blank —
        # see :func:`_cpp_exempt_full_year`. EI exemptions are always full-year.
        acc.cpp_exempt = _cpp_exempt_full_year(
            str(row["cpp_exempt_reason"]), row["cpt30_effective_date"], tax_year
        )
        acc.ei_exempt = str(row["ei_exempt_reason"]) != "none"
        employer_cpp += decimal_from_text(row["employer_cpp"])
        employer_cpp2 += decimal_from_text(row["employer_cpp2"])
        employer_ei += decimal_from_text(row["employer_ei"])

    # Fold each slip's taxable benefits into box 14 (employment income) and the
    # pensionable/insurable bases (before the box-24/26 caps and the box-28 exempt
    # zeroing below apply). A benefit key always matches a line-built accumulator
    # (a benefit is attached to a pay line), so there is nothing to create here.
    for key, bt in benefit_totals.items():
        acc = accumulators.get(key)
        if acc is None:  # pragma: no cover - a benefit always rides on a line
            continue
        acc.employment_income += bt.box14
        acc.pensionable_base += bt.pensionable
        acc.insurable_base += bt.insurable

    slips = [
        _build_slip_model(tax_year, acc, maximums)
        for acc in sorted(
            accumulators.values(),
            key=lambda a: (a.employee_id, a.province_of_employment),
        )
    ]
    portions = EmployerPortions(
        employer_cpp=employer_cpp,
        employer_cpp2=employer_cpp2,
        employer_ei=employer_ei,
    )
    return slips, portions


def _build_slip_model(tax_year: int, acc: _SlipAccumulator, maximums: AnnualMaximums) -> T4Slip:
    """Build one :class:`T4Slip` from an accumulator, dispatching on province.

    A Quebec (``QC``) slip reports the employee's QPP in box 17 (not CPP box 16),
    QPP2 in box 17A (not CPP2 box 16A), and QPIP in boxes 55/56; CPP and QPP are
    **mutually exclusive** per slip, so box 16/16A are zero on a QC slip and box
    17/17A/55/56 are zero on a non-QC slip. For a QC employee the pay line's
    ``cpp``/``cpp2`` carry the QPP/QPP2 amounts (mapped through the engine boundary),
    so ``acc.cpp``/``acc.cpp2`` feed box 17/17A directly. Box 56 caps at the
    year's QPIP maximum insurable earnings; box 26 (CPP/QPP pensionable, shared)
    stays as-is (it already carries QPP pensionable for QC).
    """
    is_qc = acc.province_of_employment == QUEBEC
    return T4Slip(
        tax_year=tax_year,
        employee_id=acc.employee_id,
        province_of_employment=acc.province_of_employment,
        sequence=0,
        box_14_employment_income=acc.employment_income,
        # CPP (16/16A) vs QPP (17/17A) — mutually exclusive per slip (RC4120).
        box_16_employee_cpp=Decimal("0") if is_qc else acc.cpp,
        box_16a_employee_cpp2=Decimal("0") if is_qc else acc.cpp2,
        box_17_employee_qpp=acc.cpp if is_qc else Decimal("0"),
        box_17a_employee_qpp2=acc.cpp2 if is_qc else Decimal("0"),
        box_18_employee_ei=acc.ei,
        # Box 20 is RPP contributions only — exclude the group-RRSP portion
        # (RC4120 box 20; A4). group_rrsp ≤ rpp per line, so this is ≥ 0.
        box_20_rpp=acc.rpp - acc.group_rrsp,
        # Box 22 — income tax deducted. For the 12 non-Quebec jurisdictions this is
        # federal + provincial. For a QUEBEC slip it is FEDERAL ONLY: the Quebec
        # provincial tax is reported on RL-1 box E and must never appear on the T4
        # (RL-1.G / RC4120). The Quebec provincial tax is not lost —
        # the RL-1 assembly reads it from the stored QC pay lines for box E.
        box_22_income_tax=(acc.federal_tax if is_qc else acc.federal_tax + acc.provincial_tax),
        # Box 24 caps at the EI maximum insurable earnings; a full-year EI
        # exemption forces it to 0 (RC4120 box 28).
        box_24_ei_insurable=(
            Decimal("0") if acc.ei_exempt else min(acc.insurable_base, maximums.ei_max_insurable)
        ),
        # Box 26 caps at the YAMPE (additional maximum pensionable earnings,
        # RC4120 Rev.25 — NOT the YMPE first ceiling); a full-year CPP/QPP
        # exemption forces it to 0 (RC4120 box 28). Shared CPP/QPP pensionable.
        box_26_cpp_pensionable=(
            Decimal("0") if acc.cpp_exempt else min(acc.pensionable_base, maximums.yampe)
        ),
        box_44_union_dues=acc.union_dues,
        box_46_charitable_donations=acc.charitable_donations,
        # Quebec QPIP: box 55 the premiums, box 56 the insurable
        # earnings capped at the QPIP maximum. Zero on a non-Quebec slip.
        box_55_qpip_premiums=acc.qpip if is_qc else Decimal("0"),
        box_56_qpip_insurable=(
            min(acc.qpip_insurable_base, maximums.qpip_max_insurable) if is_qc else Decimal("0")
        ),
        # Box 52 (pension adjustment) is operator-supplied and preserved across
        # recompute by _upsert_slip; compute never sets it.
    )


# ── Persistence ─────────────────────────────────────────────────────────────


def _upsert_slip(conn: sqlite3.Connection, slip: T4Slip) -> None:
    """Upsert one T4 slip, keyed on ``(tax_year, employee_id, province, sequence)``.

    Requires the ``UNIQUE (tax_year, employee_id, province_of_employment,
    sequence)`` constraint on ``t4_slip`` (migration 0007 — one slip per province
    of employment, RC4120). Re-running year-end overwrites the *computed* boxes but
    **preserves the operator-set boxes** (:data:`T4_SLIP_OPERATOR_BOX_FIELDS`, e.g.
    box 52 pension adjustment): those are excluded from the ``DO UPDATE`` set, so a
    recompute never clobbers a PA the operator entered. A first insert still writes
    them (from the slip's values, which compute leaves at their default 0).
    """
    box_values = [str(getattr(slip, field)) for field in T4_SLIP_BOX_FIELDS]
    updates = ", ".join(
        f"{field} = excluded.{field}"
        for field in T4_SLIP_BOX_FIELDS
        if field not in T4_SLIP_OPERATOR_BOX_FIELDS
    )
    columns = "tax_year, employee_id, province_of_employment, sequence, " + ", ".join(
        T4_SLIP_BOX_FIELDS
    )
    placeholders = ", ".join("?" for _ in range(4 + len(T4_SLIP_BOX_FIELDS)))
    execute(
        conn,
        f"INSERT INTO t4_slip ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(tax_year, employee_id, province_of_employment, sequence) "
        f"DO UPDATE SET {updates}",
        [
            slip.tax_year,
            slip.employee_id,
            slip.province_of_employment,
            slip.sequence,
            *box_values,
        ],
    )


def set_pension_adjustment(
    tax_year: int,
    employee_id: int,
    province_of_employment: str,
    amount: Decimal,
    *,
    sequence: int = 0,
    db_path: Path | str | None = None,
) -> None:
    """Set one T4 slip's box 52 pension adjustment for a year (A2, RC4120).

    The PA is supplied by the plan administrator (dollars only; Payette collects,
    it does not compute). It is per-slip: an employee with more than one
    province of employment reports the PA proportionately on each slip (RC4120), so
    the target is identified by ``(tax_year, employee_id, province, sequence)``. The
    slip must already exist (run the year-end refresh first). The value survives
    later recomputes (see :func:`_upsert_slip`).

    Args:
        tax_year: The calendar tax year.
        employee_id: The employee whose slip to update.
        province_of_employment: The slip's province of employment (T4 box 10).
        amount: The pension adjustment in whole dollars (``Decimal`` ≥ 0).
        sequence: The slip's sequence within the ``(employee, province)`` (0 today).
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ValueError: If ``amount`` is negative or has fractional cents (box 52 is
            reported in dollars only).
        NoSlipsError: If no matching T4 slip exists yet.
    """
    if amount < 0:
        raise ValueError("Pension adjustment must not be negative")
    if amount != amount.to_integral_value():
        raise ValueError("Pension adjustment (box 52) is reported in whole dollars only")
    with connect(db_path) as conn:
        cursor = execute(
            conn,
            "UPDATE t4_slip SET box_52_pension_adjustment = ? "
            "WHERE tax_year = ? AND employee_id = ? "
            "AND province_of_employment = ? AND sequence = ?",
            [str(amount), tax_year, employee_id, province_of_employment, sequence],
        )
        if cursor.rowcount == 0:
            raise NoSlipsError(
                f"No T4 slip for employee {employee_id} in {tax_year}; "
                "refresh the year-end slips before entering a pension adjustment"
            )


def set_eligible_psw_income(
    tax_year: int,
    employee_id: int,
    province_of_employment: str,
    amount: Decimal,
    *,
    sequence: int = 0,
    db_path: Path | str | None = None,
) -> None:
    """Set one T4 slip's Other Information code 96 (eligible PSW income).

    Operator-entered per slip and preserved across recomputes. The amount is a
    portion of box 14, so it must lie between zero and the slip's box 14.

    Raises:
        ValueError: If ``amount`` is negative or exceeds the slip's box 14.
        NoSlipsError: If no matching T4 slip exists yet.
    """
    if amount < 0:
        raise ValueError("Eligible personal support worker income must not be negative")
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            "SELECT box_14_employment_income FROM t4_slip "
            "WHERE tax_year = ? AND employee_id = ? "
            "AND province_of_employment = ? AND sequence = ?",
            [tax_year, employee_id, province_of_employment, sequence],
        )
        if row is None:
            raise NoSlipsError(
                f"No T4 slip for employee {employee_id} in {tax_year}; refresh the "
                "year-end slips before entering eligible personal support worker income"
            )
        if amount > decimal_from_text(row["box_14_employment_income"]):
            raise ValueError(
                "Eligible personal support worker income (code 96) cannot exceed box 14"
            )
        execute(
            conn,
            "UPDATE t4_slip SET eligible_psw_income = ? "
            "WHERE tax_year = ? AND employee_id = ? "
            "AND province_of_employment = ? AND sequence = ?",
            [str(amount), tax_year, employee_id, province_of_employment, sequence],
        )


def set_fisher_amounts(
    tax_year: int,
    employee_id: int,
    province_of_employment: str,
    *,
    gross_income: Decimal | None,
    fisher_type: int | None,
    sequence: int = 0,
    db_path: Path | str | None = None,
) -> None:
    """Set a slip's self-employed-fisher Other Information (code 17, RC4120).

    A self-employed fisher (box 29 code 17) reports gross income (Other
    Information code 78) plus a net-partnership amount (code 79, ``fisher_type``
    1) or a shareperson amount (code 80, ``fisher_type`` 2). Only the
    operator-entered gross and the type are stored; codes 79/80 report the same
    amount as box 24 and are derived at assembly (Payette collects, it does not
    invent). Like box 52 the values are per-slip and survive later
    recomputes (:func:`_upsert_slip` never touches them). Pass
    ``gross_income=None, fisher_type=None`` to clear them.

    Args:
        tax_year: The calendar tax year.
        employee_id: The employee whose slip to update.
        province_of_employment: The slip's province of employment (T4 box 10).
        gross_income: Fisher gross income (``Decimal`` ≥ 0), or ``None`` to clear.
        fisher_type: ``1`` (net partnership) or ``2`` (shareperson), or ``None``.
        sequence: The slip's sequence within the ``(employee, province)`` (0 today).
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ValueError: If ``gross_income`` is negative, or ``fisher_type`` is not
            ``1``/``2``/``None``, or exactly one of the two is set (both or
            neither must be provided).
        NoSlipsError: If no matching T4 slip exists yet.
    """
    if gross_income is not None and gross_income < 0:
        raise ValueError("Fisher gross income must not be negative")
    if fisher_type is not None and fisher_type not in (1, 2):
        raise ValueError("Fisher type must be 1 (net partnership) or 2 (shareperson)")
    if (gross_income is None) != (fisher_type is None):
        raise ValueError(
            "Fisher gross income and fisher type must be set together (or both cleared)"
        )
    with connect(db_path) as conn:
        cursor = execute(
            conn,
            "UPDATE t4_slip SET fisher_gross_income = ?, fisher_type = ? "
            "WHERE tax_year = ? AND employee_id = ? "
            "AND province_of_employment = ? AND sequence = ?",
            [
                None if gross_income is None else str(gross_income),
                fisher_type,
                tax_year,
                employee_id,
                province_of_employment,
                sequence,
            ],
        )
        if cursor.rowcount == 0:
            raise NoSlipsError(
                f"No T4 slip for employee {employee_id} in {tax_year}; "
                "refresh the year-end slips before entering fisher amounts"
            )


def set_report_type(
    tax_year: int,
    employee_id: int,
    province_of_employment: str,
    report_type_code: str,
    *,
    amendment_note: str | None = None,
    sequence: int = 0,
    db_path: Path | str | None = None,
) -> None:
    """Mark a T4 slip original / amended / cancelled (D1, RC4120 / t4.xsd).

    Sets the slip's ``report_type_code`` (``"O"`` original, ``"A"`` amended, ``"C"``
    cancelled) and optional per-slip amendment note. The mark is per-slip and
    survives a later recompute (:func:`_upsert_slip` never touches it), so the
    operator corrects the underlying pay data, recomputes, then marks the affected
    slips before generating the amendment-only submission. The note is dropped when
    the slip is set back to original (``"O"``) — an original slip carries no note.

    Args:
        tax_year: The calendar tax year.
        employee_id: The employee whose slip to update.
        province_of_employment: The slip's province of employment (T4 box 10).
        report_type_code: ``"O"``, ``"A"``, or ``"C"``.
        amendment_note: Optional reason (≤2000 chars) for an amended/cancelled slip.
        sequence: The slip's sequence within the ``(employee, province)`` (0 today).
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ValueError: If ``report_type_code`` is not ``"O"``/``"A"``/``"C"`` or the
            note exceeds 2000 characters.
        NoSlipsError: If no matching T4 slip exists yet.
    """
    if report_type_code not in ("O", "A", "C"):
        raise ValueError(
            "Report type code must be 'O' (original), 'A' (amended), or 'C' (cancelled)"
        )
    note = (amendment_note or "").strip() or None
    if note is not None and len(note) > 2000:
        raise ValueError("Amendment note must be at most 2000 characters")
    if report_type_code == "O":
        note = None  # an original slip carries no amendment note
    with connect(db_path) as conn:
        cursor = execute(
            conn,
            "UPDATE t4_slip SET report_type_code = ?, amendment_note = ? "
            "WHERE tax_year = ? AND employee_id = ? "
            "AND province_of_employment = ? AND sequence = ?",
            [report_type_code, note, tax_year, employee_id, province_of_employment, sequence],
        )
        if cursor.rowcount == 0:
            raise NoSlipsError(
                f"No T4 slip for employee {employee_id} in {tax_year}; "
                "refresh the year-end slips before marking it amended/cancelled"
            )


# The ``t4_slip`` projection matching :meth:`T4Slip.from_row`'s expectations. The
# operator-entered fisher fields (Other Information 78/79/80, code 17) and the
# amended/cancelled marker are read too — like box 52 they are preserved
# across a recompute (compute never sets them; the upsert's DO UPDATE touches only
# the box fields).
_T4_SLIP_COLUMNS = (
    "id, tax_year, employee_id, province_of_employment, sequence, "
    + ", ".join(T4_SLIP_BOX_FIELDS)
    + ", fisher_gross_income, fisher_type, eligible_psw_income, report_type_code, amendment_note"
)


def list_t4_slips(tax_year: int, *, db_path: Path | str | None = None) -> list[T4Slip]:
    """Return the persisted T4 slips for ``tax_year``, ordered by employee id.

    Args:
        tax_year: The calendar tax year.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The stored :class:`~payette.models.t4.T4Slip` rows (empty if none).
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_T4_SLIP_COLUMNS} FROM t4_slip WHERE tax_year = ? "
            "ORDER BY employee_id ASC, province_of_employment ASC, sequence ASC",
            (tax_year,),
        )
    return [T4Slip.from_row(row) for row in rows]


def refresh_t4_slips(
    tax_year: int,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> tuple[list[T4Slip], T4Summary]:
    """Recompute ``tax_year``'s T4 slips, persist them, and total the summary.

    Resolves the year's CPP/EI maximums (unless ``maximums`` is supplied),
    aggregates the finalized native + imported lines into slips, upserts each into
    ``t4_slip``, and returns the slips plus the :class:`~payette.models.t4.T4Summary`.
    This is what the year-end view calls to (re)generate a year.

    Args:
        tax_year: The calendar tax year to refresh.
        maximums: The year's annual maximums; ``None`` resolves them from the CRA
            edition in effect at year-end (:func:`resolve_maximums`).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A ``(slips, summary)`` tuple; the slips carry the assigned ids after the
        upsert, ordered by employee id.

    Raises:
        MaximumsUnavailableError: If ``maximums`` is ``None`` and the year's CRA
            edition/data is unavailable.
    """
    resolved_max = maximums if maximums is not None else resolve_maximums(tax_year, db_path=db_path)
    slips, portions = compute_t4_slips(tax_year, resolved_max, db_path=db_path)

    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            for slip in slips:
                _upsert_slip(conn, slip)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    stored = list_t4_slips(tax_year, db_path=db_path)
    summary = T4Summary.from_slips(
        tax_year,
        stored,
        employer_cpp=portions.employer_cpp,
        employer_cpp2=portions.employer_cpp2,
        employer_ei=portions.employer_ei,
    )
    _logger.info(
        "t4_slips_refreshed",
        tax_year=tax_year,
        slip_count=len(stored),
    )
    return stored, summary


# ── Output assembly (DB → renderable value objects) ──────────────────────────


def _employer_display(employer: Employer) -> tuple[str, str | None, list[str]]:
    """Return the employer's display name, payroll account, and address lines."""
    name = employer.operating_name or employer.legal_name
    account = employer.rp_account or employer.business_number
    address = address_lines(
        line1=employer.address_line1,
        line2=employer.address_line2,
        city=employer.city,
        province=employer.province,
        postal_code=employer.postal_code,
        country=employer.country,
    )
    return name, account, address


def assemble_t4_documents(
    tax_year: int,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> tuple[list[T4SlipData], T4SummaryData]:
    """Recompute a year's slips and build the renderable slip/summary data.

    Refreshes and persists the T4 slips (:func:`refresh_t4_slips`), then joins each
    to its employee (identity, SIN, address) and the employer to produce the
    :class:`~payette.output.t4.T4SlipData` /
    :class:`~payette.output.t4.T4SummaryData` the PDF renderers consume. Slips are
    ordered by employee number for a stable document order.

    Args:
        tax_year: The calendar tax year.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A ``(slip_data, summary_data)`` tuple.

    Raises:
        NoEmployerProfileError: If the employer profile is not saved.
        NoSlipsError: If the year has no reportable slips.
        MaximumsUnavailableError: If the year's CRA edition/data is unavailable.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError("Save the employer profile before generating T4 documents")

    slips, summary = refresh_t4_slips(tax_year, maximums=maximums, db_path=db_path)
    if not slips:
        raise NoSlipsError(
            f"No finalized pay lines for {tax_year}; there are no T4 slips to generate"
        )

    employer_name, employer_account, employer_address = _employer_display(employer)
    # Other Information (taxable-benefit) codes per (employee, province) slip; summed
    # per code and ordered for the facsimile PDF's Other Information area.
    other_info_by_slip = _other_information_by_slip(tax_year, db_path=db_path)

    slip_data: list[T4SlipData] = []
    for slip in slips:
        employee = get_employee(slip.employee_id, db_path=db_path)
        if employee is None:  # pragma: no cover - a slip always has an employee
            raise YearEndServiceError(f"T4 slip references unknown employee {slip.employee_id}")
        slip_other_info = [
            info
            for chunk in chunk_other_information(
                other_info_by_slip.get((slip.employee_id, slip.province_of_employment), [])
                + _fisher_other_info(slip)
                + _psw_other_info(slip)
            )
            for info in chunk
        ]
        slip_data.append(
            T4SlipData(
                tax_year=tax_year,
                employer_name=employer_name,
                employer_account=employer_account,
                employer_address_lines=employer_address,
                employee_name=employee.full_name,
                employee_first_name=employee.first_name,
                employee_last_name=employee.last_name,
                employee_sin=employee.sin,
                employee_address_lines=employee_address_lines(employee),
                # Province of employment comes from the slip (per-province
                # slips), not the employee's single current province.
                province_of_employment=slip.province_of_employment,
                dental_benefit_code=employee.dental_benefit_code,
                employment_code=employee.employment_code,
                # Box 28 exempt indicators — the same full-year CPP/QPP and EI
                # exemption the CRA XML already files, surfaced onto
                # the human copy. No new figure; render-only.
                box_28_cpp_exempt=employee.cpp_exempt_full_year(tax_year),
                box_28_ei_exempt=employee.has_ei_exemption,
                box_50_rpp_dpsp_registration_number=(
                    employer.rpp_dpsp_registration_number
                    if (slip.box_20_rpp > 0 or slip.box_52_pension_adjustment > 0)
                    else None
                ),
                box_14_employment_income=slip.box_14_employment_income,
                box_16_employee_cpp=slip.box_16_employee_cpp,
                box_16a_employee_cpp2=slip.box_16a_employee_cpp2,
                box_17_employee_qpp=slip.box_17_employee_qpp,
                box_17a_employee_qpp2=slip.box_17a_employee_qpp2,
                box_18_employee_ei=slip.box_18_employee_ei,
                box_20_rpp=slip.box_20_rpp,
                box_22_income_tax=slip.box_22_income_tax,
                box_24_ei_insurable=slip.box_24_ei_insurable,
                box_26_cpp_pensionable=slip.box_26_cpp_pensionable,
                box_44_union_dues=slip.box_44_union_dues,
                box_46_charitable_donations=slip.box_46_charitable_donations,
                box_55_qpip_premiums=slip.box_55_qpip_premiums,
                box_56_qpip_insurable=slip.box_56_qpip_insurable,
                box_52_pension_adjustment=slip.box_52_pension_adjustment,
                other_information=slip_other_info,
            )
        )
    slip_data.sort(key=lambda d: d.employee_last_name)

    # Proprietor/partner SIN(s) for an unincorporated employer (T4 Summary
    # PPRTR_SIN); surfaced onto the human copy from the stored employer
    # profile (render-only, no new figure).
    proprietor_sins = (
        [s for s in (employer.proprietor1_sin, employer.proprietor2_sin) if s]
        if employer.is_unincorporated
        else []
    )
    summary_data = T4SummaryData(
        tax_year=tax_year,
        employer_name=employer_name,
        employer_account=employer_account,
        employer_address_lines=employer_address,
        proprietor_sins=proprietor_sins,
        slip_count=summary.slip_count,
        total_employment_income=summary.total_employment_income,
        total_employee_cpp=summary.total_employee_cpp,
        total_employee_cpp2=summary.total_employee_cpp2,
        total_employee_ei=summary.total_employee_ei,
        total_rpp=summary.total_rpp,
        total_income_tax=summary.total_income_tax,
        total_ei_insurable=summary.total_ei_insurable,
        total_cpp_pensionable=summary.total_cpp_pensionable,
        total_union_dues=summary.total_union_dues,
        total_charitable_donations=summary.total_charitable_donations,
        total_pension_adjustment=summary.total_pension_adjustment,
        employer_cpp=summary.employer_cpp,
        employer_cpp2=summary.employer_cpp2,
        employer_ei=summary.employer_ei,
        total_reported_deductions=summary.total_reported_deductions,
    )
    return slip_data, summary_data


def _operator_templates_dir(db_path: Path | str | None) -> str | None:
    """Return the operator's configured fillable-form-templates dir, if any.

    Reads the ``form_templates_dir`` app setting; ``None`` lets
    :func:`payette.output.form_templates.resolve_template` use the default
    ``%APPDATA%\\Payette\\form_templates`` location. Imported lazily to avoid a
    settings-service import cycle at module load.
    """
    from payette.services.settings_service import load_app_settings

    return load_app_settings(db_path=db_path).form_templates_dir


def generate_t4_slips_pdf(
    tax_year: int,
    out_path: Path | str,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a year's T4 slips to one PDF. Runs on a worker.

    Primary path: fill the operator's **official CRA T4 fillable PDF**
    (:mod:`payette.output.form_fill`); when no template is configured/found, fall
    back to the facsimile (:func:`payette.output.t4.render_t4_slips`).

    Args:
        tax_year: The calendar tax year.
        out_path: Destination PDF path.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.
    """
    slip_data, _ = assemble_t4_documents(tax_year, maximums=maximums, db_path=db_path)
    template = resolve_template(
        FORM_T4, tax_year=tax_year, templates_dir=_operator_templates_dir(db_path)
    )
    if template is not None:
        # Primary path: fill the operator's official CRA T4 fillable PDF.
        path = write_filled(
            template, [t4_instance(slip) for slip in slip_data], out_path, strip_xfa=True
        )
        mode = "fill"
    else:
        # Fallback: the facsimile when no official template is present.
        path = render_t4_slips(slip_data, out_path)
        mode = "facsimile"
    _logger.info("t4_slips_pdf_generated", tax_year=tax_year, slip_count=len(slip_data), mode=mode)
    return path


def generate_t4_summary_pdf(
    tax_year: int,
    out_path: Path | str,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a year's T4 Summary to a PDF. Runs on a worker.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination PDF path.
        maximums: Optional annual maximums override; ``None`` resolves them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.
    """
    _, summary_data = assemble_t4_documents(tax_year, maximums=maximums, db_path=db_path)
    template = resolve_template(
        FORM_T4_SUMMARY, tax_year=tax_year, templates_dir=_operator_templates_dir(db_path)
    )
    if template is not None:
        # Primary path: fill the operator's official CRA T4 Summary fillable PDF.
        path = write_filled(template, [t4_summary_instance(summary_data)], out_path, strip_xfa=True)
        mode = "fill"
    else:
        path = render_t4_summary(summary_data, out_path)
        mode = "facsimile"
    _logger.info("t4_summary_pdf_generated", tax_year=tax_year, mode=mode)
    return path


# ── CRA T4 XML filing return ──────────────────────────────────────────────────


def _normalize_account(rp_account: str | None) -> str:
    """Return the employer payroll account as a CRA BN15 (``000000000RP0000``).

    Strips spaces/hyphens and upper-cases; validates the ``\\d{9}RP\\d{4}`` shape
    the slip/summary ``bn`` requires. Raises :class:`MissingT4FilingInfoError`
    (value-free) if the account is absent or malformed.
    """
    normalized = re.sub(r"[\s-]", "", (rp_account or "")).upper()
    if not re.match(r"^\d{9}RP\d{4}$", normalized):
        raise MissingT4FilingInfoError(
            "The employer payroll (RP) account is missing or not a valid 15-character "
            "BN (000000000RP0000); set it on the employer profile before filing the T4 XML"
        )
    return normalized


def _proprietor_sins(employer: Employer) -> tuple[str | None, str | None]:
    """Return the T4 Summary proprietor SIN(s), guarding the unincorporated case.

    A sole proprietorship or partnership must report the proprietor(s)' SIN on the
    T4 Summary (``PPRTR_SIN``, RC4120); an incorporated (or unspecified-kind)
    employer reports none. Refuses to file when the employer is unincorporated but
    no proprietor SIN is set — the box-45-shape filing guard — with a value-free
    error (the message never echoes a SIN).

    Args:
        employer: The employer profile.

    Returns:
        ``(proprietor1_sin, proprietor2_sin)`` when unincorporated (the second may
        be ``None``); ``(None, None)`` for an incorporated/unspecified employer.

    Raises:
        MissingT4FilingInfoError: If the employer is unincorporated but has no
            proprietor SIN set.
    """
    if not employer.is_unincorporated:
        return None, None
    if not employer.proprietor1_sin:
        raise MissingT4FilingInfoError(
            "The employer is a sole proprietorship/partnership but no proprietor SIN is set "
            "(T4 Summary PPRTR_SIN); add the proprietor SIN to the employer profile before filing"
        )
    return employer.proprietor1_sin, employer.proprietor2_sin


def _split_phone(phone: str | None, *, field: str) -> tuple[str, str]:
    """Split a phone number into ``(area_code, "NNN-NNNN")`` for the CRA schema.

    Uses the first ten digits found. Raises :class:`MissingT4FilingInfoError` when
    fewer than ten digits are present.
    """
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 10:
        raise MissingT4FilingInfoError(
            f"The employer {field} must contain a 10-digit phone number for the T4 XML"
        )
    return digits[0:3], f"{digits[3:6]}-{digits[6:10]}"


def _require(value: str | None, *, field: str) -> str:
    """Return a required employer field's value, or raise a clear filing error."""
    if not value or not value.strip():
        raise MissingT4FilingInfoError(
            f"The employer {field} is required for the T4 XML; set it on the employer profile"
        )
    return value.strip()


def _country_code3(country: str | None) -> str | None:
    """Map a stored 2/3-letter country to the CRA 3-alpha code, or ``None``."""
    value = (country or "").strip().upper()
    if value in ("", "CA", "CAN"):
        return "CAN" if value else None
    if value in ("US", "USA"):
        return "USA"
    return value if re.match(r"^[A-Z]{3}$", value) else None


def _address_prov(province: str | None) -> str | None:
    """Return a two-letter address province/state code, or ``None`` to omit."""
    value = (province or "").strip().upper()
    return value if re.match(r"^[A-Z]{2}$", value) else None


def _build_xml_slips(
    slips: list[T4Slip],
    employer: Employer,
    account_bn: str,
    other_info_by_slip: dict[tuple[int, str], list[OtherInfo]],
    *,
    tax_year: int,
    report_type_of: Callable[[T4Slip], str],
    db_path: Path | str | None,
) -> list[T4XmlSlip]:
    """Build the ``T4Slip`` XML value objects from stored slips (shared).

    Runs the per-slip filing guards (dental box 45, box 50 RPP registration, box 28
    exemption, box 29 employment codes) and folds each slip's Other Information
    (taxable-benefit + fisher codes), spilling >6 codes onto continuation slips. The
    ``report_type_of`` callback stamps each slip's ``rpt_tcd`` — ``lambda _: "O"``
    for the original annual return, ``lambda s: s.report_type_code`` for the
    amendment-only submission. Shared by :func:`assemble_t4_xml` and
    :func:`assemble_t4_amendment_xml` so both paths apply identical guards/mapping.
    """
    xml_slips: list[T4XmlSlip] = []
    for slip in slips:
        slip_key = (slip.employee_id, slip.province_of_employment)
        employee = get_employee(slip.employee_id, db_path=db_path)
        if employee is None:  # pragma: no cover - a slip always has an employee
            raise YearEndServiceError(f"T4 slip references unknown employee {slip.employee_id}")
        if employee.dental_benefit_code is None:
            # Box 45 is mandatory (2023+); refuse rather than guess a code.
            raise MissingT4FilingInfoError(
                f"Employee {employee.employee_number} has no dental-benefits code (T4 box 45); "
                "set it on the employee profile before filing the T4 XML"
            )
        # Box 50 filing guard: a slip that reports RPP contributions (box 20)
        # or a pension adjustment (box 52) needs the employer's RPP/DPSP
        # registration number. Refuse rather than emit an incomplete filing (RC4120).
        if (
            slip.box_20_rpp > 0 or slip.box_52_pension_adjustment > 0
        ) and not employer.rpp_dpsp_registration_number:
            raise MissingT4FilingInfoError(
                f"Employee {employee.employee_number} has RPP contributions or a pension "
                "adjustment (T4 box 20/52) but the employer RPP/DPSP registration number "
                "(box 50) is unset; add it to the employer profile before filing"
            )
        # Box 28 indicators (RC4120): checked only for a WHOLE-year exemption. A
        # mid-year CPT30 election is not full-year (box 16 > 0 → box 28 blank), so the
        # reason-coded model makes the inconsistency guard below unreachable for a
        # correctly-wired exemption rather than merely avoided.
        cpp_box28 = employee.cpp_exempt_full_year(tax_year)
        ei_box28 = employee.has_ei_exemption
        # Box 28 inconsistency guard: a full-year exemption cannot coexist with
        # the corresponding contribution (RC4120: leave box 28 blank if box 16/18 > 0).
        if cpp_box28 and slip.box_16_employee_cpp > 0:
            raise T4ExemptionInconsistencyError(
                f"Employee {employee.employee_number} is flagged CPP-exempt (box 28) but has "
                "CPP contributions (box 16); clear the exemption or correct the pay lines"
            )
        if ei_box28 and slip.box_18_employee_ei > 0:
            raise T4ExemptionInconsistencyError(
                f"Employee {employee.employee_number} is flagged EI-exempt (box 28) but has "
                "EI premiums (box 18); clear the exemption or correct the pay lines"
            )
        # Box 29 employment-code guards: box-14-blank contradiction and the
        # self-employed-fisher completeness/consistency rules (RC4120).
        _guard_employment_code(employee, slip)
        _guard_psw_income(employee, slip)
        # Quebec box guards: CPP/QPP mutual exclusivity and QPIP province.
        _guard_quebec_boxes(employee, slip)
        # Other Information overflow: at most 6 codes ride on the primary
        # slip; any more spill onto continuation slips (reusing the sequence
        # slip identity) that repeat the employee identity and carry only the extra
        # codes with zeroed boxes, so the numbered-box amounts are reported once and
        # the split slips still total the employee's YTD. The fisher Other
        # Information (codes 78/79/80, code 17) is merged with the taxable-benefit
        # codes before chunking.
        oi_chunks = chunk_other_information(
            other_info_by_slip.get(slip_key, []) + _fisher_other_info(slip) + _psw_other_info(slip)
        )
        primary = T4XmlSlip(
            account_bn=account_bn,
            surname=employee.last_name,
            given_name=employee.first_name or None,
            initial=(employee.middle_name or "")[:1] or None,
            address_line1=employee.address_line1,
            address_line2=employee.address_line2,
            city=employee.city,
            province_code=_address_prov(employee.province),
            country_code=_country_code3(employee.country),
            postal_code=employee.postal_code,
            sin=employee.sin,
            employee_number=employee.employee_number,
            # Box 10 comes from the slip (per-province slips).
            province_of_employment=slip.province_of_employment,
            dental_benefit_code=employee.dental_benefit_code,
            cpp_exempt=cpp_box28,
            ei_exempt=ei_box28,
            employment_code=employee.employment_code,
            # rpt_tcd — 'O' for the annual return; the slip's stored mark for an
            # amendment. An overflow continuation slip inherits it via model_copy.
            report_type_code=report_type_of(slip),
            rpp_dpsp_registration_number=(
                employer.rpp_dpsp_registration_number
                if (slip.box_20_rpp > 0 or slip.box_52_pension_adjustment > 0)
                else None
            ),
            box_14_employment_income=slip.box_14_employment_income,
            box_16_employee_cpp=slip.box_16_employee_cpp,
            box_16a_employee_cpp2=slip.box_16a_employee_cpp2,
            box_17_employee_qpp=slip.box_17_employee_qpp,
            box_17a_employee_qpp2=slip.box_17a_employee_qpp2,
            box_18_employee_ei=slip.box_18_employee_ei,
            box_20_rpp=slip.box_20_rpp,
            box_22_income_tax=slip.box_22_income_tax,
            box_24_ei_insurable=slip.box_24_ei_insurable,
            box_26_cpp_pensionable=slip.box_26_cpp_pensionable,
            box_44_union_dues=slip.box_44_union_dues,
            box_46_charitable_donations=slip.box_46_charitable_donations,
            box_55_qpip_premiums=slip.box_55_qpip_premiums,
            box_56_qpip_insurable=slip.box_56_qpip_insurable,
            box_52_pension_adjustment=slip.box_52_pension_adjustment,
            other_information=oi_chunks[0] if oi_chunks else [],
        )
        xml_slips.append(primary)
        for extra in oi_chunks[1:]:
            xml_slips.append(overflow_slip(primary, extra))
    return xml_slips


def _filing_transmitter(
    employer: Employer,
    *,
    tax_year: int,
    language: str,
    submission_ref: str | None,
) -> tuple[T4XmlTransmitter, str, str, str, str, str]:
    """Validate the employer filing fields and build the T619 transmitter.

    Shared by the original and amendment assembly paths. Validates the employer's
    payroll (RP) account and contact name/phone/email to the CRA shapes so a data
    problem is reported against the employer profile. Returns the transmitter plus
    the ``(account_bn, employer_name, contact_name, area_code, phone)`` the summary
    reuses.

    Raises:
        MissingT4FilingInfoError: If a required employer filing field is missing or
            malformed.
    """
    account_bn = _normalize_account(employer.rp_account)
    contact_name = _require(employer.contact_name, field="contact name")
    contact_email = _require(employer.contact_email, field="contact email")
    area_code, phone = _split_phone(employer.contact_phone, field="contact phone")
    employer_name = employer.operating_name or employer.legal_name

    transmitter = T4XmlTransmitter(
        account_bn15=account_bn,
        submission_ref=submission_ref or f"T4{tax_year}",
        summary_count=1,
        language=language,
        name=employer_name[:35],
        country_code="CAN",
        contact_name=contact_name[:35],
        contact_area_code=area_code,
        contact_phone=phone,
        contact_extension=None,
        contact_email=contact_email[:60],
    )
    return transmitter, account_bn, employer_name, contact_name, area_code, phone


def assemble_t4_xml(
    tax_year: int,
    *,
    maximums: AnnualMaximums | None = None,
    language: str = "E",
    submission_ref: str | None = None,
    db_path: Path | str | None = None,
) -> T4XmlReturn:
    """Recompute a year's slips and assemble the CRA T4 filing return.

    Refreshes/persists the slips, then builds the validated
    :class:`~payette.output.t4_xml.T4XmlReturn` — the T619 transmitter (from the
    employer identity), one ``T4Slip`` per employee, and the ``T4Summary``. The
    employer's payroll (RP) account, contact name/phone/email are validated to the
    CRA shapes here so a data problem is reported against the employer profile.

    Args:
        tax_year: The calendar tax year.
        maximums: Optional annual maximums override; ``None`` resolves them.
        language: Filing language code, ``"E"`` or ``"F"``.
        submission_ref: Optional submission reference (≤8 alphanumeric); a stable
            default of ``T4<year>`` is used when omitted.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled :class:`~payette.output.t4_xml.T4XmlReturn`.

    Raises:
        NoEmployerProfileError: If the employer profile is not saved.
        NoSlipsError: If the year has no reportable slips.
        MissingT4FilingInfoError: If a required employer filing field is missing
            or malformed, or a box-20/52 slip lacks the box-50 registration number.
        T4ExemptionInconsistencyError: If a box-28 exemption contradicts a reported
            CPP (box 16) or EI (box 18) contribution.
        MaximumsUnavailableError: If the year's CRA edition/data is unavailable.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError("Save the employer profile before generating the T4 XML")

    slips, summary = refresh_t4_slips(tax_year, maximums=maximums, db_path=db_path)
    if not slips:
        raise NoSlipsError(f"No finalized pay lines for {tax_year}; there is no T4 return to file")

    transmitter, account_bn, employer_name, contact_name, area_code, phone = _filing_transmitter(
        employer, tax_year=tax_year, language=language, submission_ref=submission_ref
    )
    # Proprietor SIN(s) for an unincorporated employer; refuses to file if required
    # but unset. None/None for an incorporated employer.
    proprietor1_sin, proprietor2_sin = _proprietor_sins(employer)

    # Other Information (taxable-benefit) codes per (employee, province) slip.
    other_info_by_slip = _other_information_by_slip(tax_year, db_path=db_path)

    # Original annual return: every slip is filed as original ('O'), regardless of
    # any amended/cancelled mark a slip may carry (those are filed via the separate
    # amendment-only submission — never mixed with originals, RC4120).
    xml_slips = _build_xml_slips(
        slips,
        employer,
        account_bn,
        other_info_by_slip,
        tax_year=tax_year,
        report_type_of=lambda _slip: "O",
        db_path=db_path,
    )

    xml_summary = T4XmlSummary(
        account_bn=account_bn,
        employer_name_lines=[employer_name[:100]],
        address_line1=employer.address_line1,
        address_line2=employer.address_line2,
        city=employer.city,
        province_code=_address_prov(employer.province),
        country_code=_country_code3(employer.country),
        postal_code=employer.postal_code,
        contact_name=contact_name[:100],
        contact_area_code=area_code,
        contact_phone=phone,
        contact_extension=None,
        tax_year=tax_year,
        # slp_cnt counts the physical slips filed, so it must include the Other
        # Information overflow/continuation slips (>6 codes) that `_build_xml_slips`
        # appends — not just the per-employee count `summary.slip_count`.
        slip_count=len(xml_slips),
        proprietor1_sin=proprietor1_sin,
        proprietor2_sin=proprietor2_sin,
        total_employment_income=summary.total_employment_income,
        total_employee_cpp=summary.total_employee_cpp,
        total_employee_cpp2=summary.total_employee_cpp2,
        total_employee_ei=summary.total_employee_ei,
        total_rpp=summary.total_rpp,
        total_income_tax=summary.total_income_tax,
        total_pension_adjustment=summary.total_pension_adjustment,
        employer_cpp=summary.employer_cpp,
        employer_cpp2=summary.employer_cpp2,
        employer_ei=summary.employer_ei,
    )
    return T4XmlReturn(transmitter=transmitter, slips=xml_slips, summary=xml_summary)


def generate_t4_xml(
    tax_year: int,
    out_path: Path | str,
    *,
    maximums: AnnualMaximums | None = None,
    language: str = "E",
    submission_ref: str | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and write a year's CRA T4 filing XML. Runs on a worker.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.xml`` path.
        maximums: Optional annual maximums override; ``None`` resolves them.
        language: Filing language code, ``"E"`` or ``"F"``.
        submission_ref: Optional submission reference; defaults to ``T4<year>``.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written XML path.
    """
    return_data = assemble_t4_xml(
        tax_year,
        maximums=maximums,
        language=language,
        submission_ref=submission_ref,
        db_path=db_path,
    )
    path = render_t4_xml(return_data, out_path)
    _logger.info("t4_xml_generated", tax_year=tax_year, slip_count=len(return_data.slips))
    return path


# ── Amended / cancelled submission (RC4120) ───────────────────────────────────


class NoAmendedSlipsError(YearEndServiceError):
    """Raised when an amendment submission is requested but no slip is marked A/C.

    The amendment-only submission carries just the slips the operator marked
    amended (``"A"``) or cancelled (``"C"``); with none marked there is nothing to
    file. Refuse rather than emit an empty amendment (RC4120: an amended submission
    must not mix in original slips, and an empty one is meaningless).
    """


def assemble_t4_amendment_xml(
    tax_year: int,
    *,
    language: str = "E",
    submission_ref: str | None = None,
    db_path: Path | str | None = None,
) -> T4XmlReturn:
    """Assemble an **amendment-only** CRA T4 submission (D1, RC4120).

    Reads the year's **stored** slips (no recompute — the operator has already
    corrected the pay data, recomputed, and marked the affected slips), keeps only
    those marked amended (``"A"``) or cancelled (``"C"``), and builds a
    :class:`~payette.output.t4_xml.T4XmlReturn` whose every slip carries its A/C
    ``rpt_tcd`` and whose summary is **amended** (``rpt_tcd = "A"`` — the summary
    type has no ``"C"``). RC4120 forbids mixing original slips into an amendment, so
    only A/C slips are included; the :class:`~payette.output.t4_xml.T4XmlReturn`
    validator enforces the no-mixing rule as a final gate.

    The summary totals (and its employer CPP/CPP2/EI portions) are summed over the
    **included** slips only, so the amendment file self-reconciles (slip sum =
    summary total). The optional ``fileramendmentnote`` joins the distinct per-slip
    amendment notes.

    Args:
        tax_year: The calendar tax year.
        language: Filing language code, ``"E"`` or ``"F"``.
        submission_ref: Optional submission reference (≤8 alphanumeric); a stable
            default of ``T4A<year>`` (distinct from the original ``T4<year>``) is
            used when omitted.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled amendment :class:`~payette.output.t4_xml.T4XmlReturn`.

    Raises:
        NoEmployerProfileError: If the employer profile is not saved.
        NoAmendedSlipsError: If no stored slip is marked amended/cancelled.
        MissingT4FilingInfoError: If a required employer filing field is missing or
            malformed, or a box-20/52 slip lacks the box-50 registration number.
        T4ExemptionInconsistencyError: If a box-28 exemption contradicts a reported
            CPP/EI contribution on an amended slip.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError(
            "Save the employer profile before generating the T4 amendment XML"
        )

    stored = list_t4_slips(tax_year, db_path=db_path)
    amended = [slip for slip in stored if slip.report_type_code in ("A", "C")]
    if not amended:
        raise NoAmendedSlipsError(
            f"No {tax_year} T4 slip is marked amended or cancelled; mark the affected "
            "slips before generating the amendment submission"
        )

    transmitter, account_bn, employer_name, contact_name, area_code, phone = _filing_transmitter(
        employer,
        tax_year=tax_year,
        language=language,
        submission_ref=submission_ref or f"T4A{tax_year}",
    )
    # Proprietor SIN(s) for an unincorporated employer; the amended summary
    # carries the same PPRTR_SIN as the original.
    proprietor1_sin, proprietor2_sin = _proprietor_sins(employer)

    other_info_by_slip = _other_information_by_slip(tax_year, db_path=db_path)
    xml_slips = _build_xml_slips(
        amended,
        employer,
        account_bn,
        other_info_by_slip,
        tax_year=tax_year,
        report_type_of=lambda slip: slip.report_type_code,
        db_path=db_path,
    )

    # Employer portions for the amended slips only, so the amendment summary's
    # boxes 27/27A/19 total exactly the slips in the file.
    with connect(db_path) as conn:
        portions_by_slip = _employer_portions_by_slip(conn, tax_year)
    employer_cpp = Decimal("0")
    employer_cpp2 = Decimal("0")
    employer_ei = Decimal("0")
    for slip in amended:
        portions = portions_by_slip.get((slip.employee_id, slip.province_of_employment))
        if portions is not None:
            employer_cpp += portions.employer_cpp
            employer_cpp2 += portions.employer_cpp2
            employer_ei += portions.employer_ei

    summary = T4Summary.from_slips(
        tax_year,
        amended,
        employer_cpp=employer_cpp,
        employer_cpp2=employer_cpp2,
        employer_ei=employer_ei,
    )

    # Join the distinct per-slip amendment notes (order preserved) into the single
    # summary fileramendmentnote; None when no slip carried a note (it is optional).
    seen: dict[str, None] = {}
    for slip in amended:
        note = (slip.amendment_note or "").strip()
        if note:
            seen.setdefault(note, None)
    amendment_note = "; ".join(seen) or None

    xml_summary = T4XmlSummary(
        account_bn=account_bn,
        employer_name_lines=[employer_name[:100]],
        address_line1=employer.address_line1,
        address_line2=employer.address_line2,
        city=employer.city,
        province_code=_address_prov(employer.province),
        country_code=_country_code3(employer.country),
        postal_code=employer.postal_code,
        contact_name=contact_name[:100],
        contact_area_code=area_code,
        contact_phone=phone,
        contact_extension=None,
        tax_year=tax_year,
        # Count the physical slips filed, incl. Other Information overflow slips.
        slip_count=len(xml_slips),
        report_type_code="A",
        amendment_note=amendment_note,
        proprietor1_sin=proprietor1_sin,
        proprietor2_sin=proprietor2_sin,
        total_employment_income=summary.total_employment_income,
        total_employee_cpp=summary.total_employee_cpp,
        total_employee_cpp2=summary.total_employee_cpp2,
        total_employee_ei=summary.total_employee_ei,
        total_rpp=summary.total_rpp,
        total_income_tax=summary.total_income_tax,
        total_pension_adjustment=summary.total_pension_adjustment,
        employer_cpp=summary.employer_cpp,
        employer_cpp2=summary.employer_cpp2,
        employer_ei=summary.employer_ei,
    )
    return T4XmlReturn(transmitter=transmitter, slips=xml_slips, summary=xml_summary)


def generate_t4_amendment_xml(
    tax_year: int,
    out_path: Path | str,
    *,
    language: str = "E",
    submission_ref: str | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and write a year's amended/cancelled T4 submission. On a worker.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.xml`` path.
        language: Filing language code, ``"E"`` or ``"F"``.
        submission_ref: Optional submission reference; defaults to ``T4A<year>``.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written XML path.
    """
    return_data = assemble_t4_amendment_xml(
        tax_year,
        language=language,
        submission_ref=submission_ref,
        db_path=db_path,
    )
    path = render_t4_xml(return_data, out_path)
    _logger.info("t4_amendment_xml_generated", tax_year=tax_year, slip_count=len(return_data.slips))
    return path
