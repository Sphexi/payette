# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Native payroll-run computation, storage, and YTD tracking.

This service owns the ``native`` pay-run path: for a given pay date it resolves
the CRA edition in effect, computes each active employee's per-period
deductions through the synchronous calculation boundary
(:func:`payette.engine.interface.calculate`) carrying year-to-date
figures so the annual CPP/CPP2/EI caps apply, derives the employer-side amounts
(:func:`payette.engine.employer_side.employer_contribution`), and stores
the run and its lines. A separate :func:`finalize_run` locks a reviewed draft;
:func:`create_reversing_adjustment` provides the simple v1 correction path.

Design notes
------------
* **Fully synchronous.** Payroll math is fast and CPU-bound; the whole run
  computes inline — only the CRA download uses a worker.
* **YTD spans native + imported lines.** :func:`ytd_totals` aggregates prior
  finalized native lines and all imported lines in the tax year, before the run's
  pay date, so caps and CPP2 activation are correct. Monetary sums are done in
  Python with :class:`~decimal.Decimal` — never via SQL ``SUM`` (which would cast
  the TEXT money columns to float).
* **Draft/finalized.** A draft recomputes (recreating a draft for a pay date
  replaces the prior draft); a finalized native run is immutable and, per the
  ``idx_pay_run_native_finalized`` unique index, unique per pay date (idempotency).
  Corrections use a reversing adjustment, never an edit.
* **Income-tax storage.** See :class:`~payette.models.payrun.PayLine` for the
  federal/provincial split convention (``L`` and bonus tax fold into federal so
  ``federal_tax + provincial_tax`` is the exact total income tax withheld).

CPP pensionable months (PM)
---------------------------
:func:`pensionable_months` derives the CRA ``PM`` value from the employee's date
of birth: 12 for a normal working-age year, prorated in the year the employee
turns 18 (CPP starts the month **after** the 18th birthday) or 70 (CPP stops in
the month of the 70th birthday). Employees outside the 18-70 contribution range
for a whole year would have PM = 0; that case is not supported by the automatic
native path in v1 (:class:`CppAgeError`) — flagged for follow-up. The CPT30
voluntary election (and the other reason-coded CPP/EI exemptions) further prorate
or zero the period via :func:`resolve_cpp_period`.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from payette.db import connect, execute, fetch_all, fetch_one
from payette.engine.editions import Edition, resolve
from payette.engine.employer_side import employer_contribution
from payette.engine.interface import (
    DeductionRequest,
    calculate,
    employer_ei_multiplier,
    quebec_employer_qpip,
)
from payette.logging import get_logger
from payette.models.benefit import (
    PAY_BENEFIT_FIELDS,
    BenefitInput,
    BenefitType,
    PayBenefit,
)
from payette.models.employee import Employee
from payette.models.payrun import LineInput, PayLine, PayRun
from payette.services.employee_service import EMPLOYEE_COLUMNS

_logger = get_logger("payette.services.payruns")

_CENT = Decimal("0.01")


def _round_cent(value: Decimal) -> Decimal:
    """Round a monetary amount to the nearest cent (CRA rule, round half up)."""
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


# ── Errors ────────────────────────────────────────────────────────────────────


class PayRunServiceError(Exception):
    """Base class for pay-run service errors."""


class PayRunNotFoundError(PayRunServiceError):
    """Raised when a referenced pay run does not exist."""


class DuplicateFinalizedRunError(PayRunServiceError):
    """Raised when a finalized native run already exists for a pay date.

    Enforces idempotency: at most one finalized native run per pay date.
    """


class RunNotDraftError(PayRunServiceError):
    """Raised when finalizing a run that is not a draft."""


class MissingHoursError(PayRunServiceError):
    """Raised when an hourly employee has no hours supplied for the run."""


class CppAgeError(PayRunServiceError):
    """Raised when an employee has no CPP-pensionable months in the tax year.

    The employee is outside the 18-70 CPP contribution range for the whole year
    (PM would be 0), which the automatic native path does not support in v1.
    """


class InconsistentLineError(PayRunServiceError):
    """Raised when a stored line's net does not reconcile with its components.

    A defensive guard at finalize time: net must equal
    ``gross + bonus - all withholdings`` exactly, or the run is refused.
    """


class ReversibleRunError(PayRunServiceError):
    """Raised when a reversing adjustment is requested for an ineligible run."""


class ReopenBlockedError(PayRunServiceError):
    """Raised when a finalized run cannot be safely unlocked back to a draft.

    Reopening a finalized run is refused when downstream state was computed from
    it and would silently desync — a *later* finalized run in the same tax year
    (whose YTD/caps carried this run forward), generated T4 slips, or a remittance
    period covering it that the operator has already marked remitted. The message
    lists every blocking reason. Soft advisories (a payment file was produced) are
    reported separately by :func:`check_reopen_finalized`, not raised here.
    """


# ── YTD ─────────────────────────────────────────────────────────────────────


class YtdTotals(BaseModel):
    """Year-to-date statutory totals for one employee, before a pay date.

    All values are :class:`~decimal.Decimal`, fed to the calculation boundary so
    the annual CPP/CPP2/EI caps and CPP2 activation apply. The model is frozen.

    Attributes:
        cpp: YTD employee CPP contributions (``D``).
        cpp2: YTD employee CPP2 contributions (``D2``).
        ei: YTD employee EI premiums (``D1``).
        pensionable: YTD pensionable earnings (``PIYTD``); gross + bonus of prior
            lines (v1 treats gross as pensionable).
    """

    model_config = ConfigDict(frozen=True)

    cpp: Decimal = Decimal("0")
    cpp2: Decimal = Decimal("0")
    ei: Decimal = Decimal("0")
    pensionable: Decimal = Decimal("0")


class ExcludedEmployee(BaseModel):
    """An active employee left out of an automatic native run, with the reason.

    Emitted by :func:`create_native_draft` instead of aborting the whole run when
    an employee cannot be computed automatically (currently: no CPP-pensionable
    months in the tax year — outside the 18-70 range — which v1 handles via
    imported entries). The UI surfaces these so the operator knows who was
    skipped and why. The model is frozen.
    """

    model_config = ConfigDict(frozen=True)

    employee_id: int
    employee_number: str
    name: str
    reason: str


class NativeDraftResult(BaseModel):
    """The outcome of :func:`create_native_draft`: the run plus any skipped employees.

    ``run`` is the created draft (with computed lines for every eligible
    employee); ``excluded`` lists active employees on the run's frequency that
    were skipped (see :class:`ExcludedEmployee`) — empty in the common case. The
    model is frozen.
    """

    model_config = ConfigDict(frozen=True)

    run: PayRun
    excluded: list[ExcludedEmployee] = []


def _ytd_totals_conn(
    conn: sqlite3.Connection, employee_id: int, tax_year: int, before: date
) -> YtdTotals:
    """Aggregate an employee's YTD totals using an open connection.

    Sums, in :class:`~decimal.Decimal`, the CPP/CPP2/EI and pensionable earnings
    over the employee's prior **finalized** lines in ``tax_year`` with a pay date
    strictly before ``before`` — finalized native runs plus finalized imported
    runs (imported entries feed YTD once finalized). Draft imported batches —
    e.g. a QuickBooks import whose withholding split the operator has not yet
    completed — are deliberately excluded so a half-completed import
    cannot pollute a native run's caps. Never uses SQL ``SUM`` on the TEXT money
    columns.
    """
    rows = fetch_all(
        conn,
        "SELECT pl.gross, pl.bonus, pl.cpp, pl.cpp2, pl.ei "
        "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
        "WHERE pl.employee_id = ? "
        "AND pr.pay_date >= ? AND pr.pay_date <= ? AND pr.pay_date < ? "
        "AND pr.status = 'finalized'",
        (
            employee_id,
            f"{tax_year}-01-01",
            f"{tax_year}-12-31",
            before.isoformat(),
        ),
    )

    cpp = Decimal("0")
    cpp2 = Decimal("0")
    ei = Decimal("0")
    pensionable = Decimal("0")
    for row in rows:
        cpp += Decimal(str(row["cpp"]))
        cpp2 += Decimal(str(row["cpp2"]))
        ei += Decimal(str(row["ei"]))
        pensionable += Decimal(str(row["gross"])) + Decimal(str(row["bonus"]))

    return YtdTotals(cpp=cpp, cpp2=cpp2, ei=ei, pensionable=pensionable)


def _ytd_totals_all_conn(
    conn: sqlite3.Connection, tax_year: int, before: date
) -> dict[int, YtdTotals]:
    """Aggregate every employee's YTD statutory totals in one pass.

    A single ``GROUP BY``-style query for a whole pay run, replacing the
    per-employee :func:`_ytd_totals_conn` call inside the build loop (so the loop
    issues one YTD query, not one per employee). Applies the exact same filter —
    finalized native + imported lines in ``tax_year`` with a pay date strictly
    before ``before`` — and sums CPP/CPP2/EI and pensionable earnings in
    :class:`~decimal.Decimal` in Python (never SQL ``SUM`` on the TEXT money
    columns). Because every line of one native run shares the run's pay
    date, ``before`` is constant across the loop, so this pre-aggregation is exact.

    Args:
        conn: An open connection.
        tax_year: The calendar tax year.
        before: Only lines whose pay date is strictly earlier are included.

    Returns:
        A mapping of employee id to :class:`YtdTotals`; employees with no prior
        finalized lines are absent (the caller substitutes a zero total).
    """
    rows = fetch_all(
        conn,
        "SELECT pl.employee_id, pl.gross, pl.bonus, pl.cpp, pl.cpp2, pl.ei "
        "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
        "WHERE pr.pay_date >= ? AND pr.pay_date <= ? AND pr.pay_date < ? "
        "AND pr.status = 'finalized'",
        (
            f"{tax_year}-01-01",
            f"{tax_year}-12-31",
            before.isoformat(),
        ),
    )

    acc: dict[int, dict[str, Decimal]] = {}
    for row in rows:
        employee_id = int(row["employee_id"])
        sums = acc.setdefault(
            employee_id,
            {
                "cpp": Decimal("0"),
                "cpp2": Decimal("0"),
                "ei": Decimal("0"),
                "pensionable": Decimal("0"),
            },
        )
        sums["cpp"] += Decimal(str(row["cpp"]))
        sums["cpp2"] += Decimal(str(row["cpp2"]))
        sums["ei"] += Decimal(str(row["ei"]))
        sums["pensionable"] += Decimal(str(row["gross"])) + Decimal(str(row["bonus"]))

    return {employee_id: YtdTotals(**sums) for employee_id, sums in acc.items()}


class YtdLineTotals(BaseModel):
    """Year-to-date totals for every paystub line item, for one employee.

    Where :class:`YtdTotals` carries only the statutory figures the engine needs
    for caps, this carries the full breakdown a paystub's *year-to-date* column
    shows — earnings and every deduction — summed over the employee's finalized
    lines (native + imported) in the tax year up to and **including** a pay date.
    All values are :class:`~decimal.Decimal`, summed in Python (never via
    SQL ``SUM`` on the TEXT money columns). The model is frozen.

    Attributes:
        gross: YTD base gross earnings (excludes bonus).
        bonus: YTD bonus/retroactive earnings.
        federal_tax: YTD federal income tax withheld.
        provincial_tax: YTD provincial income tax withheld.
        cpp: YTD employee CPP contributions.
        cpp2: YTD employee CPP2 contributions.
        ei: YTD employee EI premiums.
        rpp: YTD registered-pension-plan contributions.
        union_dues: YTD union dues.
        other_deductions: YTD other deductions.
        net: YTD net pay.
    """

    model_config = ConfigDict(frozen=True)

    gross: Decimal = Decimal("0")
    bonus: Decimal = Decimal("0")
    federal_tax: Decimal = Decimal("0")
    provincial_tax: Decimal = Decimal("0")
    cpp: Decimal = Decimal("0")
    cpp2: Decimal = Decimal("0")
    ei: Decimal = Decimal("0")
    rpp: Decimal = Decimal("0")
    union_dues: Decimal = Decimal("0")
    other_deductions: Decimal = Decimal("0")
    net: Decimal = Decimal("0")


# The ``pay_line`` money columns summed by :func:`ytd_line_totals`, matching the
# fields of :class:`YtdLineTotals` one-for-one.
_YTD_LINE_FIELDS: tuple[str, ...] = (
    "gross",
    "bonus",
    "federal_tax",
    "provincial_tax",
    "cpp",
    "cpp2",
    "ei",
    "rpp",
    "union_dues",
    "other_deductions",
    "net",
)


def _ytd_line_totals_conn(
    conn: sqlite3.Connection, employee_id: int, tax_year: int, through: date
) -> YtdLineTotals:
    """Aggregate an employee's full YTD line totals using an open connection.

    Sums every paystub line item over the employee's **finalized** lines in
    ``tax_year`` with a pay date on or before ``through`` (inclusive — so a run's
    own finalized line is counted in its own paystub's YTD column). Native and
    imported finalized lines both count (imported entries feed YTD); draft
    runs are excluded. All sums are done in :class:`~decimal.Decimal`.
    """
    columns = ", ".join(f"pl.{field}" for field in _YTD_LINE_FIELDS)
    rows = fetch_all(
        conn,
        f"SELECT {columns} "
        "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
        "WHERE pl.employee_id = ? "
        "AND pr.pay_date >= ? AND pr.pay_date <= ? "
        "AND pr.status = 'finalized'",
        (
            employee_id,
            f"{tax_year}-01-01",
            through.isoformat(),
        ),
    )
    sums = {field: Decimal("0") for field in _YTD_LINE_FIELDS}
    for row in rows:
        for field in _YTD_LINE_FIELDS:
            sums[field] += Decimal(str(row[field]))
    return YtdLineTotals(**sums)


def ytd_line_totals(
    employee_id: int,
    tax_year: int,
    through: date,
    *,
    db_path: Path | str | None = None,
) -> YtdLineTotals:
    """Return an employee's full YTD paystub line totals through ``through``.

    Args:
        employee_id: The employee to aggregate.
        tax_year: The calendar tax year.
        through: Lines whose pay date is on or before this are included
            (inclusive), so the current run's finalized line is counted.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The aggregated :class:`YtdLineTotals`.
    """
    with connect(db_path) as conn:
        return _ytd_line_totals_conn(conn, employee_id, tax_year, through)


def ytd_totals(
    employee_id: int,
    tax_year: int,
    before: date,
    *,
    db_path: Path | str | None = None,
) -> YtdTotals:
    """Return an employee's YTD statutory totals before ``before`` in ``tax_year``.

    Args:
        employee_id: The employee to aggregate.
        tax_year: The calendar tax year.
        before: Only lines whose pay date is strictly earlier are included.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The aggregated :class:`YtdTotals`.
    """
    with connect(db_path) as conn:
        return _ytd_totals_conn(conn, employee_id, tax_year, before)


# ── CPP pensionable months (PM) ─────────────────────────────────────────────


def _pensionable_window(date_of_birth: date, tax_year: int) -> tuple[int, int]:
    """Return the (first, last) CPP-contributory month in ``tax_year`` by age.

    Applies the CRA age rule (CPP contributions guide / T4127): an employee
    contributes from the month **after** the month they turn 18 through the month
    they turn 70. Returns a ``(start_month, end_month)`` pair; ``start_month >
    end_month`` denotes no contributory months this year (under 18 all year, or
    already past 70 before the year began).
    """
    birth_month = date_of_birth.month
    turns_18_year = date_of_birth.year + 18
    turns_70_year = date_of_birth.year + 70

    # First pensionable month in the year: January if already 18+ before the
    # year, the month after the 18th birthday in the turning-18 year, or "after
    # December" (i.e. none this year) if not yet 18.
    if turns_18_year < tax_year:
        start_month = 1
    elif turns_18_year == tax_year:
        start_month = birth_month + 1
    else:
        start_month = 13

    # Last pensionable month in the year: December if still under 70 through the
    # year, the month of the 70th birthday in the turning-70 year, or "before
    # January" (none this year) if already past 70.
    if turns_70_year > tax_year:
        end_month = 12
    elif turns_70_year == tax_year:
        end_month = birth_month
    else:
        end_month = 0

    return start_month, end_month


def pensionable_months(date_of_birth: date, tax_year: int) -> int:
    """Return the number of CPP-pensionable months (``PM``) in ``tax_year``.

    Applies the CRA age rule (CPP contributions guide / T4127): an employee
    contributes to CPP from the month **after** the month they turn 18 through
    the month they turn 70. For a normal working-age year this is 12; it is
    prorated in the year the employee turns 18 or 70. Returns 0 when the employee
    is under 18 for the whole year or already past 70 before the year — cases the
    automatic native path does not support in v1 (the caller raises
    :class:`CppAgeError`). The CPT30 voluntary-stop election prorates this further
    — see :func:`resolve_cpp_period`.

    Args:
        date_of_birth: The employee's date of birth.
        tax_year: The calendar year of the pay date.

    Returns:
        The pensionable-month count, an integer in 0-12.
    """
    start_month, end_month = _pensionable_window(date_of_birth, tax_year)
    return max(0, min(12, end_month - start_month + 1))


def resolve_cpp_period(employee: Employee, tax_year: int, pay_date: date) -> tuple[bool, int]:
    """Resolve the CPP treatment of one pay period for ``employee``.

    Returns ``(zero_cpp, cpp_months)`` where ``zero_cpp`` means no CPP may be
    withheld this period (the pensionable base is forced to ``0``) and
    ``cpp_months`` is the T4127 ``PM`` factor to pass to the engine (the annual CPP
    maximum and the $3,500 basic exemption prorate by ``PM/12``).

    Reason-coded exemptions (replacing the old ``cpp_exempt`` boolean, which never
    reached the period calculation):

    * ``none`` / ``age`` — normal CPP; ``PM`` is the age-based month count.
    * ``excluded_employment`` / ``other`` — a full-year statutory exemption: zero
      CPP every period.
    * ``cpt30_election`` — Form CPT30 stops contributions from
      :attr:`Employee.cpt30_effective_date`. If the election is in effect for the
      whole year (effective on/before Jan 1) it behaves as a full-year exemption;
      if it takes effect mid-year, the contributory months are those **before** the
      effective month (``PM`` capped there, CRA "up to and including the month
      before the election becomes effective"), and periods paid on/after the
      effective date are zeroed. A pay date before the effective date contributes
      normally at the prorated ``PM``.

    Args:
        employee: The employee whose CPP treatment to resolve.
        tax_year: The calendar tax year of the pay date.
        pay_date: The date wages are paid (governs the CPT30 stop).

    Returns:
        ``(zero_cpp, cpp_months)``. ``cpp_months`` is always ≥ 1 (a valid engine
        input); when ``zero_cpp`` it is irrelevant because the base is ``0``.
    """
    pm = pensionable_months(employee.date_of_birth, tax_year)

    if not employee.has_cpp_exemption:  # none / age → contribute normally
        return False, pm

    if employee.cpp_exempt_reason == "cpt30_election":
        eff = employee.cpt30_effective_date
        if eff is None or eff <= date(tax_year, 1, 1):
            # In effect the whole year → fully exempt (PM irrelevant, base is 0).
            return True, max(1, pm)
        if eff > date(tax_year, 12, 31):
            # Election takes effect in a later year → contributes normally this year.
            return False, pm
        # Mid-year election: contributory months are those before the effective
        # month; cap the age window's end at (effective month minus 1).
        start_month, end_month = _pensionable_window(employee.date_of_birth, tax_year)
        end_month = min(end_month, eff.month - 1)
        pm = max(0, min(12, end_month - start_month + 1))
        return (pay_date >= eff), max(1, pm)

    # excluded_employment / other → full-year statutory exemption.
    return True, max(1, pm)


# ── Pay-line persistence ──────────────────────────────────────────────────────

# The ``pay_line`` columns in a fixed order, excluding the autoincrement ``id``.
_PAY_LINE_FIELDS: tuple[str, ...] = (
    "pay_run_id",
    "employee_id",
    "origin",
    "gross",
    "bonus",
    "federal_tax",
    "provincial_tax",
    "cpp",
    "cpp2",
    "ei",
    "rpp",
    "group_rrsp",
    "union_dues",
    "charitable_donations",
    "other_deductions",
    "net",
    "employer_cpp",
    "employer_cpp2",
    "employer_ei",
    "td1_federal_claim_code",
    "td1_provincial_claim_code",
    "province_of_employment",
    "insurable_hours",
    "cpp_pensionable_earnings",
    "ei_insurable_earnings",
    "qpip",
    "employer_qpip",
    "qpip_insurable_earnings",
)

# Full projection (id first) for reads, matching PayLine.from_row's expectations.
_PAY_LINE_COLUMNS = "id, " + ", ".join(_PAY_LINE_FIELDS)

# ``pay_run`` columns in read order (matching PayRun.from_row).
_PAY_RUN_COLUMNS = (
    "id, pay_date, period_start, period_end, pay_period, edition_id, "
    "origin, import_batch_id, status, created_at"
)


def _line_params(line: PayLine) -> list[object]:
    """Build the ordered bind parameters for ``_PAY_LINE_FIELDS``.

    Money fields serialise to canonical ``Decimal`` strings; everything
    else passes through unchanged.
    """
    values = line.model_dump()
    params: list[object] = []
    for field in _PAY_LINE_FIELDS:
        value = values[field]
        # Every Decimal (money fields and the ``insurable_hours`` quantity) is
        # stored as a canonical decimal string; ``None``/ints pass through.
        if isinstance(value, Decimal):
            params.append(str(value))
        else:
            params.append(value)
    return params


def _insert_line(conn: sqlite3.Connection, line: PayLine) -> int:
    """Insert one pay line using an open connection; return its new row id.

    The id is needed to attach ``pay_benefit`` rows to the line.
    """
    placeholders = ", ".join("?" for _ in _PAY_LINE_FIELDS)
    cursor = execute(
        conn,
        f"INSERT INTO pay_line ({', '.join(_PAY_LINE_FIELDS)}) VALUES ({placeholders})",
        _line_params(line),
    )
    line_id = cursor.lastrowid
    if line_id is None:  # pragma: no cover - internal invariant
        raise PayRunServiceError("pay_line row vanished immediately after insert")
    return line_id


def _insert_benefit(conn: sqlite3.Connection, benefit: PayBenefit) -> None:
    """Insert one ``pay_benefit`` row using an open connection.

    Money is stored as a canonical decimal string; the boolean treatment
    flags are stored as 0/1 integers.
    """
    values = benefit.model_dump()
    params: list[object] = []
    for field in PAY_BENEFIT_FIELDS:
        value = values[field]
        if isinstance(value, Decimal):
            params.append(str(value))
        elif isinstance(value, bool):
            params.append(1 if value else 0)
        elif field == "benefit_type":
            params.append(value.value)
        else:
            params.append(value)
    placeholders = ", ".join("?" for _ in PAY_BENEFIT_FIELDS)
    execute(
        conn,
        f"INSERT INTO pay_benefit ({', '.join(PAY_BENEFIT_FIELDS)}) VALUES ({placeholders})",
        params,
    )


def insert_pay_line(conn: sqlite3.Connection, line: PayLine) -> None:
    """Insert one pay line on an open connection (public helper).

    The single source of truth for ``pay_line`` persistence — including the
    canonical decimal-TEXT money serialization. Reused by the imports
    service so imported lines are written exactly like native ones.
    Call inside an explicit transaction.

    Args:
        conn: An open connection with an active transaction.
        line: The :class:`~payette.models.payrun.PayLine` to insert.
    """
    _insert_line(conn, line)


def _get_lines_conn(conn: sqlite3.Connection, pay_run_id: int) -> list[PayLine]:
    """Return a run's lines (ordered by id) using an open connection."""
    rows = fetch_all(
        conn,
        f"SELECT {_PAY_LINE_COLUMNS} FROM pay_line WHERE pay_run_id = ? ORDER BY id ASC",
        (pay_run_id,),
    )
    return [PayLine.from_row(row) for row in rows]


def _get_run_conn(conn: sqlite3.Connection, pay_run_id: int) -> PayRun | None:
    """Return one pay run using an open connection, or ``None``."""
    row = fetch_one(
        conn,
        f"SELECT {_PAY_RUN_COLUMNS} FROM pay_run WHERE id = ?",
        (pay_run_id,),
    )
    return None if row is None else PayRun.from_row(row)


# ── Native line computation ───────────────────────────────────────────────────


def _compute_gross(employee: Employee, line_input: LineInput | None) -> Decimal:
    """Compute an employee's base gross for the period.

    Salaried employees earn their per-period ``pay_rate``; hourly employees earn
    ``pay_rate x hours`` (hours supplied per run). Raises :class:`MissingHoursError`
    for an hourly employee without hours.
    """
    if employee.pay_type == "salary":
        return employee.pay_rate
    if line_input is None or line_input.hours is None:
        raise MissingHoursError(
            f"Hourly employee {employee.employee_number} needs hours for this run"
        )
    return _round_cent(employee.pay_rate * line_input.hours)


def _build_native_line(
    conn: sqlite3.Connection,
    *,
    pay_run_id: int,
    employee: Employee,
    line_input: LineInput | None,
    edition: Edition,
    tax_year: int,
    pay_date: date,
    ytd: YtdTotals,
) -> PayLine:
    """Compute one native pay line for ``employee`` and persist it.

    Resolves gross and pensionable months, calls the calculation boundary with the
    run's pinned ``edition`` carrying the pre-aggregated ``ytd`` (so the annual
    caps apply), derives the employer-side amounts, stores the line, and returns
    it. Raises :class:`MissingHoursError` / :class:`CppAgeError` for unsupported
    inputs; the caller's transaction rolls back on any error.
    """
    assert employee.id is not None  # employees read from the DB always have an id

    gross = _compute_gross(employee, line_input)
    bonus = line_input.bonus if line_input is not None else Decimal("0")

    # Reason-coded CPP/EI exemptions — drive the PERIOD calc, not
    # just T4 box 28. resolve_cpp_period applies the age rule, full-year exemptions
    # and CPT30 mid-year proration; an EI exemption zeroes insurable earnings for
    # the whole year.
    zero_cpp, pm = resolve_cpp_period(employee, tax_year, pay_date)
    zero_ei = employee.has_ei_exemption
    if not zero_cpp and pm < 1:
        # A genuinely age-out employee (outside 18-70 all year) with no exemption is
        # still skip-and-reported; an exempt employee never trips this.
        raise CppAgeError(
            f"Employee {employee.employee_number} has no CPP-pensionable months in "
            f"{tax_year} (outside the 18-70 contribution range); not supported by the "
            "automatic pay run in v1"
        )

    # Taxable benefits. Resolve each benefit's CRA treatment for the
    # period (T4130), then fold the taxable/pensionable/insurable portions into the
    # deduction request. A non-cash benefit raises the income-tax / CPP / EI *base*
    # used for withholding but is NOT paid in cash — it never increases gross or
    # net; the extra tax/CPP is withheld from the employee's cash wages. With no
    # benefits the request is identical to the earlier path (overrides stay None).
    cash_earnings = gross + bonus
    resolved_benefits = [
        PayBenefit.resolve(bi.benefit_type, bi.amount, pay_line_id=0, cash_earnings=cash_earnings)
        for bi in (line_input.benefits if line_input is not None else [])
    ]
    box14_benefit = sum((b.amount for b in resolved_benefits if b.in_box14), Decimal("0"))
    pensionable_benefit = sum((b.amount for b in resolved_benefits if b.pensionable), Decimal("0"))
    insurable_benefit = sum((b.amount for b in resolved_benefits if b.insurable), Decimal("0"))

    # A CPP/EI exemption zeroes the whole relevant base for the period (it dominates
    # any taxable-benefit pensionable/insurable split); otherwise the override is the
    # benefit-aware base, or None ("same as gross") when there are no benefits.
    pensionable_earnings = (
        Decimal("0") if zero_cpp else ((gross + pensionable_benefit) if resolved_benefits else None)
    )
    insurable_earnings = (
        Decimal("0") if zero_ei else ((gross + insurable_benefit) if resolved_benefits else None)
    )

    req = DeductionRequest(
        province=employee.province_of_employment,
        pay_period=employee.pay_period,
        # Factor I (tax base) includes the taxable benefit; the pensionable (PI)
        # and insurable (IE) overrides carry only the pensionable/insurable
        # portions so, e.g., a non-cash auto benefit is CPP- but not EI-bearing.
        gross_pay=gross + box14_benefit,
        pensionable_earnings=pensionable_earnings,
        insurable_earnings=insurable_earnings,
        federal_claim_code=employee.td1_federal_claim_code,
        provincial_claim_code=employee.td1_provincial_claim_code,
        rpp_contributions=employee.rpp_default,
        union_dues=employee.union_dues_default,
        # TD1 deductions that reduce tax at source: HD prescribed-zone
        # (northern) deduction and F1 authorised annual deductions (letter of
        # authority). The Ontario tax-reduction dependant counts (factor Y) are
        # applied inside the calculation boundary using the edition's per-dependant
        # amount; non-ON employees are unaffected.
        prescribed_zone=employee.prescribed_zone_deduction,
        annual_deductions=employee.authorized_annual_deductions,
        on_dependants_children=employee.on_dependants_count,
        on_dependants_disabled=employee.on_disabled_dependants_count,
        additional_tax=employee.additional_tax,
        bonus=bonus,
        ytd_cpp=ytd.cpp,
        ytd_cpp2=ytd.cpp2,
        ytd_ei=ytd.ei,
        ytd_pensionable=ytd.pensionable,
        cpp_months=pm,
    )
    resp = calculate(req, edition)

    emp = employer_contribution(resp, ei_multiplier=employer_ei_multiplier(edition))

    # Quebec QPIP. For a QC employee the response carries the QPIP
    # premium (box 55); the employer QPIP match comes through the calculation
    # boundary. For a non-Quebec line ``resp.qpip_premium`` is 0, so both
    # are 0 and the boundary short-circuits without loading the QPIP table. The QPIP
    # insurable base (box 56) is left ``None`` — "same as gross + bonus" — mirroring
    # ``ei_insurable_earnings`` on the native path (the base's default is gross +
    # bonus, which is QPIP-insurable including the bonus).
    qpip = resp.qpip_premium
    employer_qpip = quebec_employer_qpip(resp.qpip_premium, edition)

    # Income-tax split convention (see PayLine): provincial verbatim; federal
    # absorbs L, the bonus tax, and the ±cent periodic-rounding reconciliation so
    # federal + provincial equals the exact total income tax withheld.
    #
    # TD1 "total income is less than the total claim amount": the
    # employer deducts NO income tax (federal + provincial), but CPP and EI still
    # apply. We zero the income-tax components post-calc (the confirmed faithful
    # representation — the engine has no such input) and remove that tax from the
    # period withholdings so the employee keeps it in net.
    if employee.no_income_tax:
        federal_tax = Decimal("0")
        provincial_tax = Decimal("0")
        income_tax_withheld = resp.total_tax + (
            resp.bonus_tax if resp.bonus_tax is not None else Decimal("0")
        )
        period_deductions = resp.total_deductions - income_tax_withheld
    else:
        bonus_tax = resp.bonus_tax if resp.bonus_tax is not None else Decimal("0")
        provincial_tax = resp.provincial_tax
        federal_tax = resp.total_tax - resp.provincial_tax + bonus_tax
        period_deductions = resp.total_deductions

    rpp = employee.rpp_default
    # group_rrsp is the RRSP portion of rpp (factor F), not an extra deduction —
    # it does not further reduce net; it only excludes itself from T4 box 20.
    group_rrsp = employee.group_rrsp_default
    union_dues = employee.union_dues_default
    charitable_donations = employee.charitable_donations_default
    other_deductions = Decimal("0")
    net = (
        (gross + bonus)
        - period_deductions
        - rpp
        - union_dues
        - charitable_donations
        - other_deductions
    )

    line = PayLine(
        pay_run_id=pay_run_id,
        employee_id=employee.id,
        origin="native",
        gross=gross,
        bonus=bonus,
        federal_tax=federal_tax,
        provincial_tax=provincial_tax,
        cpp=resp.cpp_total,
        cpp2=resp.cpp2,
        ei=resp.ei_premium,
        rpp=rpp,
        group_rrsp=group_rrsp,
        union_dues=union_dues,
        charitable_donations=charitable_donations,
        other_deductions=other_deductions,
        net=net,
        employer_cpp=emp.employer_cpp,
        employer_cpp2=emp.employer_cpp2,
        employer_ei=emp.employer_ei,
        qpip=qpip,
        employer_qpip=employer_qpip,
        td1_federal_claim_code=employee.td1_federal_claim_code,
        td1_provincial_claim_code=employee.td1_provincial_claim_code,
        province_of_employment=employee.province_of_employment,
        # Retain the entered hours perpetually (proof-of-math, ROE block 15A);
        # salaried lines carry no hours (``None``).
        insurable_hours=(line_input.hours if line_input is not None else None),
    )
    line_id = _insert_line(conn, line)
    # Persist the resolved taxable-benefit rows against the new line id. They
    # cascade with the line when a draft recomputes, so they are re-inserted from
    # the operator's line inputs on the next draft build.
    for benefit in resolved_benefits:
        _insert_benefit(conn, benefit.model_copy(update={"pay_line_id": line_id}))
    return line


# ── Public API ────────────────────────────────────────────────────────────────


def create_native_draft(
    *,
    pay_date: date,
    period_start: date,
    period_end: date,
    pay_period: int,
    line_inputs: dict[int, LineInput] | None = None,
    db_path: Path | str | None = None,
) -> NativeDraftResult:
    """Create a native draft pay run for ``pay_date`` and compute its lines.

    Resolves the CRA edition in effect on ``pay_date`` (raising
    :class:`~payette.engine.editions.NoEditionError` if none), then computes a
    line for every active employee whose pay-period frequency matches
    ``pay_period``, carrying YTD so caps apply. Any existing **draft** native run
    for the same pay date is replaced (drafts recompute); a **finalized** native
    run for that date makes this refuse (:class:`DuplicateFinalizedRunError`).

    Args:
        pay_date: The date wages are paid.
        period_start: First day of the pay period.
        period_end: Last day of the pay period.
        pay_period: The run's pay-period frequency; employees with this frequency
            are included.
        line_inputs: Optional per-employee inputs keyed by employee id (hours for
            hourly employees, and any bonus).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A :class:`NativeDraftResult`: the created draft :class:`PayRun` (with its
        assigned id) and any active employees skipped (``excluded``). An employee
        with no CPP-pensionable months in the tax year (outside the 18-70 range) is
        **skipped and reported** rather than aborting the whole run — the run still
        computes for everyone else; the operator handles the skipped ones via
        imported entries in v1.

    Raises:
        NoEditionError: If no CRA edition covers ``pay_date``.
        DuplicateFinalizedRunError: If a finalized native run exists for the date.
        MissingHoursError: If an hourly employee has no hours supplied (a data-entry
            omission the operator must fix; this still aborts the draft).
    """
    inputs = line_inputs or {}
    tax_year = pay_date.year
    # Resolve up front so a missing edition fails before any write.
    edition = resolve(pay_date, db_path=db_path)

    with connect(db_path) as conn:
        existing_final = fetch_one(
            conn,
            "SELECT id FROM pay_run "
            "WHERE pay_date = ? AND origin = 'native' AND status = 'finalized'",
            (pay_date.isoformat(),),
        )
        if existing_final is not None:
            raise DuplicateFinalizedRunError(
                f"A finalized native pay run already exists for {pay_date.isoformat()}"
            )

        conn.execute("BEGIN")
        try:
            # Replace any prior draft for this date — drafts recompute.
            execute(
                conn,
                "DELETE FROM pay_run WHERE pay_date = ? AND origin = 'native' AND status = 'draft'",
                (pay_date.isoformat(),),
            )
            created_at = datetime.now(UTC).isoformat()
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, edition_id, "
                " origin, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'native', 'draft', ?)",
                (
                    pay_date.isoformat(),
                    period_start.isoformat(),
                    period_end.isoformat(),
                    pay_period,
                    edition.id,
                    created_at,
                ),
            )
            run_id = cursor.lastrowid
            if run_id is None:  # pragma: no cover - internal invariant
                raise PayRunServiceError("pay_run row vanished immediately after insert")

            emp_rows = fetch_all(
                conn,
                f"SELECT {EMPLOYEE_COLUMNS} FROM employee "
                "WHERE status = 'active' AND pay_period = ? ORDER BY employee_number ASC",
                (pay_period,),
            )
            # Pre-aggregate every employee's prior-finalized YTD in one pass so the
            # build loop issues a single YTD query, not one per employee.
            ytd_by_employee = _ytd_totals_all_conn(conn, tax_year, pay_date)
            line_count = 0
            excluded: list[ExcludedEmployee] = []
            for row in emp_rows:
                employee = Employee.from_row(row)
                assert employee.id is not None  # rows read from the DB always have an id
                try:
                    _build_native_line(
                        conn,
                        pay_run_id=run_id,
                        employee=employee,
                        line_input=inputs.get(employee.id),
                        edition=edition,
                        tax_year=tax_year,
                        pay_date=pay_date,
                        ytd=ytd_by_employee.get(employee.id, YtdTotals()),
                    )
                except CppAgeError as exc:
                    # Skip-and-report: an out-of-CPP-range employee does not abort the
                    # run for everyone else. _build_native_line raises before any write
                    # for this employee, so no partial line exists to roll back.
                    excluded.append(
                        ExcludedEmployee(
                            employee_id=employee.id,
                            employee_number=employee.employee_number,
                            name=employee.full_name,
                            reason=str(exc),
                        )
                    )
                    continue
                line_count += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info(
        "pay_run_draft_created",
        pay_run_id=run_id,
        pay_date=pay_date.isoformat(),
        edition=edition.label,
        line_count=line_count,
        excluded_count=len(excluded),
    )
    run = get_run(run_id, db_path=db_path)
    if run is None:  # pragma: no cover - internal invariant
        raise PayRunServiceError("pay_run vanished immediately after creation")
    return NativeDraftResult(run=run, excluded=excluded)


def reconciled_net(line: PayLine) -> Decimal:
    """Return the net a pay line must equal: ``gross + bonus`` less all withholdings.

    The single source of truth for the net-reconciliation invariant: net is
    ``gross + bonus`` minus every deduction term the native build applies in
    :func:`_build_native_line` (income tax, CPP/CPP2/EI, RPP, union dues,
    charitable donations, and other deductions). Shared by the native finalize
    guard (:func:`_validate_line`) and the imported finalize guard
    (:func:`payette.services.imports._guard_reconciles`) so the two can never
    diverge. ``group_rrsp`` is a reclassification of ``rpp`` (T4 box 20), not an
    extra deduction, and so is excluded.

    Args:
        line: The pay line to reconcile.

    Returns:
        The net implied by the line's earnings and withholdings.
    """
    return (
        line.gross
        + line.bonus
        - line.federal_tax
        - line.provincial_tax
        - line.cpp
        - line.cpp2
        - line.ei
        - line.rpp
        - line.union_dues
        - line.charitable_donations
        - line.other_deductions
    )


def _validate_line(line: PayLine) -> None:
    """Guard that a line's net reconciles with its components."""
    expected_net = reconciled_net(line)
    if expected_net != line.net:
        raise InconsistentLineError(
            f"Pay line {line.id} net {line.net} does not equal computed net {expected_net}"
        )


def finalize_run(pay_run_id: int, *, db_path: Path | str | None = None) -> PayRun:
    """Validate a draft run's lines and finalize (lock) it.

    A finalized run is immutable and feeds remittances/T4s. For native runs the
    one-finalized-per-pay-date rule is enforced (the DB unique index plus an
    explicit pre-check), so a second finalized native run for the same date is
    refused (:class:`DuplicateFinalizedRunError`, idempotency).

    Args:
        pay_run_id: The draft run to finalize.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The finalized :class:`PayRun`.

    Raises:
        PayRunNotFoundError: If the run does not exist.
        RunNotDraftError: If the run is not a draft.
        InconsistentLineError: If any line fails net reconciliation.
        DuplicateFinalizedRunError: If another finalized native run exists for
            the pay date.
    """
    with connect(db_path) as conn:
        run = _get_run_conn(conn, pay_run_id)
        if run is None:
            raise PayRunNotFoundError(f"No pay run with id {pay_run_id}")
        if run.status != "draft":
            raise RunNotDraftError(f"Pay run {pay_run_id} is not a draft (status {run.status})")

        if run.origin == "native":
            other = fetch_one(
                conn,
                "SELECT id FROM pay_run "
                "WHERE pay_date = ? AND origin = 'native' AND status = 'finalized' AND id != ?",
                (run.pay_date.isoformat(), pay_run_id),
            )
            if other is not None:
                raise DuplicateFinalizedRunError(
                    f"A finalized native pay run already exists for {run.pay_date.isoformat()}"
                )

        for line in _get_lines_conn(conn, pay_run_id):
            _validate_line(line)

        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "UPDATE pay_run SET status = 'finalized' WHERE id = ? AND status = 'draft'",
                (pay_run_id,),
            )
            if cursor.rowcount == 0:  # pragma: no cover - concurrent change guard
                raise RunNotDraftError(f"Pay run {pay_run_id} could not be finalized")
            conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            # The unique index fired: another finalized native run for this date.
            conn.execute("ROLLBACK")
            raise DuplicateFinalizedRunError(
                f"A finalized native pay run already exists for {run.pay_date.isoformat()}"
            ) from exc
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("pay_run_finalized", pay_run_id=pay_run_id, pay_date=run.pay_date.isoformat())
    finalized = get_run(pay_run_id, db_path=db_path)
    if finalized is None:  # pragma: no cover - internal invariant
        raise PayRunServiceError("pay_run vanished immediately after finalize")
    return finalized


def delete_run(pay_run_id: int, *, db_path: Path | str | None = None) -> None:
    """Delete a native **draft** pay run and its lines.

    Discards a computed-but-unfinalized native draft (e.g. one abandoned
    mid-review). The delete cascades to the run's ``pay_line`` rows — and their
    ``pay_benefit`` and cheque/EFT-assignment rows — via the schema's
    ``ON DELETE CASCADE`` foreign keys. Only drafts are removable: a finalized run
    is immutable and feeds remittances/T4s, so correcting one goes through
    :func:`reopen_finalized_run` (unlock to draft), never a direct delete. Imported
    entries are managed by the imports service, not here.

    Args:
        pay_run_id: The native draft run to delete.
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        PayRunNotFoundError: If the run does not exist.
        RunNotDraftError: If the run is finalized (only drafts are deletable).
        PayRunServiceError: If the run is an imported entry (managed elsewhere).
    """
    with connect(db_path) as conn:
        run = _get_run_conn(conn, pay_run_id)
        if run is None:
            raise PayRunNotFoundError(f"No pay run with id {pay_run_id}")
        if run.origin != "native":
            raise PayRunServiceError(
                f"Pay run {pay_run_id} is an imported entry; manage it from Imports, "
                "not the pay-run list"
            )
        if run.status != "draft":
            raise RunNotDraftError(
                f"Pay run {pay_run_id} is not a draft (status {run.status}); a finalized "
                "run is immutable — reopen it to a draft first"
            )

        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "DELETE FROM pay_run WHERE id = ? AND origin = 'native' AND status = 'draft'",
                (pay_run_id,),
            )
            if cursor.rowcount == 0:  # pragma: no cover - concurrent change guard
                raise RunNotDraftError(f"Pay run {pay_run_id} could not be deleted")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("pay_run_deleted", pay_run_id=pay_run_id, pay_date=run.pay_date.isoformat())


class ReopenCheck(BaseModel):
    """The result of pre-checking whether a finalized run can be unlocked.

    ``blocked`` lists the hard reasons reopening is refused (empty → the run can be
    reopened); ``warnings`` lists soft advisories the operator should see but may
    proceed past (e.g. a payment file was already produced). The model is frozen.
    """

    model_config = ConfigDict(frozen=True)

    blocked: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def can_reopen(self) -> bool:
        """Whether the run has no hard blocks (soft warnings do not prevent it)."""
        return not self.blocked


def _reopen_hard_blocks(conn: sqlite3.Connection, run: PayRun) -> list[str]:
    """Collect every reason a finalized run must not be unlocked to a draft.

    Each reason names downstream state computed from this run that a reopen would
    silently desync: a later finalized run in the tax year (its YTD/caps carried
    this one forward), generated T4 slips, or a covering remittance already marked
    remitted (CRA, precise per-period; Revenu Québec, conservative per-year).
    """
    reasons: list[str] = []
    year = run.pay_date.year

    later = fetch_one(
        conn,
        "SELECT id FROM pay_run WHERE origin = 'native' AND status = 'finalized' "
        "AND id != ? AND pay_date > ? AND pay_date <= ?",
        (run.id, run.pay_date.isoformat(), f"{year}-12-31"),
    )
    if later is not None:
        reasons.append(
            f"A later finalized pay run exists in {year}; reopening this one would "
            "leave the later run's year-to-date totals and caps stale. Reopen the "
            "most recent run first."
        )

    if fetch_one(conn, "SELECT id FROM t4_slip WHERE tax_year = ?", (year,)) is not None:
        reasons.append(
            f"T4 slips have been generated for {year}; reopening a run would desync "
            "them. Delete or regenerate the year-end slips first."
        )

    remittance_block = _remittance_remitted_block(conn, run)
    if remittance_block is not None:
        reasons.append(remittance_block)

    return reasons


def _remittance_remitted_block(conn: sqlite3.Connection, run: PayRun) -> str | None:
    """Return a block reason if a remittance covering ``run`` is marked remitted.

    The CRA source-deduction remittance is checked precisely — the run's pay date
    is mapped to its remitter period and blocked only if *that* period is remitted.
    The Revenu Québec remittance (Quebec employers only) is checked conservatively:
    any remitted RQ period in the tax year blocks, since a QC run's deductions are
    remitted to RQ and the period mapping is frequency-specific. ``None`` means no
    remittance dependency stands in the way.
    """
    year = run.pay_date.year

    rq_remitted = fetch_one(
        conn,
        "SELECT id FROM rq_remittance WHERE tax_year = ? AND status = 'remitted'",
        (year,),
    )
    if rq_remitted is not None:
        return (
            "A Revenu Québec remittance has been marked remitted this year; reopening "
            "a run could desync a filed RQ remittance. Clear the RQ remitted mark first."
        )

    remitted = fetch_all(
        conn,
        "SELECT period_label FROM remittance WHERE tax_year = ? AND status = 'remitted'",
        (year,),
    )
    if not remitted:
        return None
    remitted_labels = {row["period_label"] for row in remitted}

    # Local import: the remittance service depends on nothing here, but importing it
    # at module load would couple two service modules; a function-level import keeps
    # the boundary one-directional.
    from payette.services.remittances import (
        UnsupportedRemitterFrequencyError,
        period_for_pay_date,
        resolve_frequency,
    )

    employer = fetch_one(conn, "SELECT remitter_type FROM employer LIMIT 1")
    remitter_type = employer["remitter_type"] if employer is not None else None
    try:
        frequency = resolve_frequency(remitter_type)
        label = period_for_pay_date(run.pay_date, frequency).label
    except UnsupportedRemitterFrequencyError:
        return (
            "A remittance has been marked remitted this year but the run's period "
            "cannot be determined (no valid remitter frequency is set); reopening is "
            "blocked to protect filed remittances."
        )
    if label in remitted_labels:
        return (
            f"The remittance for period {label}, which covers this run's pay date, has "
            "been marked remitted; reopening would desync a filed remittance."
        )
    return None


def _reopen_soft_warnings(conn: sqlite3.Connection, run: PayRun) -> list[str]:
    """Collect soft advisories about reopening a finalized run (never blocking).

    Artifacts already produced from the run — a cheque register / EFT file, or a
    Record of Employment whose block-15 insurable figures were computed from this
    run's lines — may have been submitted or handed out. The operator should be
    reminded before reopening, but the stored figures remain correctable (and an
    ROE can be amended), so these warn rather than block.
    """
    warnings: list[str] = []
    if fetch_one(conn, "SELECT pay_run_id FROM cheque_assignment WHERE pay_run_id = ?", (run.id,)):
        warnings.append(
            "A cheque register was already produced for this run; any cheques handed "
            "out will not match if you change the figures."
        )
    if fetch_one(conn, "SELECT pay_run_id FROM eft_assignment WHERE pay_run_id = ?", (run.id,)):
        warnings.append(
            "An EFT file was already produced for this run; if it was submitted to the "
            "bank, the payment will not match a changed run."
        )
    # A Record of Employment reports insurable earnings/hours computed from the
    # finalized lines up to its last-day-paid. A run on or before that date fed the
    # ROE, so changing it desyncs a filed ROE (last_day_paid NULL → still in draft,
    # warn conservatively).
    roe_issued = fetch_one(
        conn,
        "SELECT r.id FROM roe r JOIN pay_line pl ON pl.employee_id = r.employee_id "
        "WHERE pl.pay_run_id = ? AND (r.last_day_paid IS NULL OR r.last_day_paid >= ?) "
        "LIMIT 1",
        (run.id, run.pay_date.isoformat()),
    )
    if roe_issued is not None:
        warnings.append(
            "A Record of Employment covering an employee in this run has been created; "
            "if it was submitted to Service Canada, its insurable hours/earnings will "
            "not match a changed run — you may need to amend it."
        )
    return warnings


def check_reopen_finalized(pay_run_id: int, *, db_path: Path | str | None = None) -> ReopenCheck:
    """Pre-check whether a finalized native run can be unlocked back to a draft.

    Returns the hard blocks (empty → reopen is allowed) and soft warnings without
    mutating anything, so the UI can refuse with reasons, or confirm past warnings,
    before calling :func:`reopen_finalized_run`.

    Args:
        pay_run_id: The finalized native run to check.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A :class:`ReopenCheck`.

    Raises:
        PayRunNotFoundError: If the run does not exist.
        ReversibleRunError: If the run is not a finalized native run.
    """
    with connect(db_path) as conn:
        run = _get_run_conn(conn, pay_run_id)
        if run is None:
            raise PayRunNotFoundError(f"No pay run with id {pay_run_id}")
        if run.origin != "native" or run.status != "finalized":
            raise ReversibleRunError(
                f"Pay run {pay_run_id} is not a finalized native run; cannot reopen it"
            )
        return ReopenCheck(
            blocked=tuple(_reopen_hard_blocks(conn, run)),
            warnings=tuple(_reopen_soft_warnings(conn, run)),
        )


def reopen_finalized_run(pay_run_id: int, *, db_path: Path | str | None = None) -> PayRun:
    """Unlock a finalized native run back to a **draft** (guarded).

    The v1 correction path for "I need to redo a run I just finalized": rather than
    editing an immutable finalized run, this reverts its status to ``draft`` so the
    operator can edit/recompute and re-finalize it, or delete it. The hard guards of
    :func:`check_reopen_finalized` are re-enforced here (so a direct call is as safe
    as the UI path): a run is refused if a later finalized run exists in the tax
    year, if T4 slips were generated, or if a covering remittance is marked
    remitted. Soft warnings (a payment file was produced) do **not** block and are
    the caller's to surface.

    Args:
        pay_run_id: The finalized native run to unlock.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The reopened :class:`PayRun` (now a draft).

    Raises:
        PayRunNotFoundError: If the run does not exist.
        ReversibleRunError: If the run is not a finalized native run.
        ReopenBlockedError: If a hard guard refuses the reopen.
    """
    with connect(db_path) as conn:
        run = _get_run_conn(conn, pay_run_id)
        if run is None:
            raise PayRunNotFoundError(f"No pay run with id {pay_run_id}")
        if run.origin != "native" or run.status != "finalized":
            raise ReversibleRunError(
                f"Pay run {pay_run_id} is not a finalized native run; cannot reopen it"
            )
        blocks = _reopen_hard_blocks(conn, run)
        if blocks:
            raise ReopenBlockedError(" ".join(blocks))

        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "UPDATE pay_run SET status = 'draft' WHERE id = ? AND status = 'finalized'",
                (pay_run_id,),
            )
            if cursor.rowcount == 0:  # pragma: no cover - concurrent change guard
                raise ReversibleRunError(f"Pay run {pay_run_id} could not be reopened")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("pay_run_reopened", pay_run_id=pay_run_id, pay_date=run.pay_date.isoformat())
    reopened = get_run(pay_run_id, db_path=db_path)
    if reopened is None:  # pragma: no cover - internal invariant
        raise PayRunServiceError("pay_run vanished immediately after reopen")
    return reopened


def create_reversing_adjustment(
    source_run_id: int,
    *,
    pay_date: date | None = None,
    db_path: Path | str | None = None,
) -> PayRun:
    """Create a draft native run that reverses a finalized native run.

    The simple v1 correction path: rather than editing an immutable finalized
    run, this creates a new native **draft** whose lines negate every figure of
    the source run's lines. Finalizing it backs out the source run's YTD/
    remittance impact; the operator then creates a fresh, correct run. Because
    the one-finalized-native-run-per-date rule still applies, a reversal that
    reuses the source date must be given a different ``pay_date`` (the reversal
    can be finalized only when no other finalized native run occupies that date).

    Args:
        source_run_id: The finalized native run to reverse.
        pay_date: The reversing run's pay date; defaults to the source's pay date.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The created reversing draft :class:`PayRun`.

    Raises:
        PayRunNotFoundError: If the source run does not exist.
        ReversibleRunError: If the source run is not a finalized native run.
    """
    with connect(db_path) as conn:
        source = _get_run_conn(conn, source_run_id)
        if source is None:
            raise PayRunNotFoundError(f"No pay run with id {source_run_id}")
        if source.origin != "native" or source.status != "finalized":
            raise ReversibleRunError(
                f"Pay run {source_run_id} is not a finalized native run; cannot reverse it"
            )

        target_date = pay_date if pay_date is not None else source.pay_date
        source_lines = _get_lines_conn(conn, source_run_id)

        conn.execute("BEGIN")
        try:
            created_at = datetime.now(UTC).isoformat()
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, edition_id, "
                " origin, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'native', 'draft', ?)",
                (
                    target_date.isoformat(),
                    source.period_start.isoformat(),
                    source.period_end.isoformat(),
                    source.pay_period,
                    source.edition_id,
                    created_at,
                ),
            )
            run_id = cursor.lastrowid
            if run_id is None:  # pragma: no cover - internal invariant
                raise PayRunServiceError("pay_run row vanished immediately after insert")

            for src in source_lines:
                reversal = PayLine(
                    pay_run_id=run_id,
                    employee_id=src.employee_id,
                    origin="native",
                    gross=-src.gross,
                    bonus=-src.bonus,
                    federal_tax=-src.federal_tax,
                    provincial_tax=-src.provincial_tax,
                    cpp=-src.cpp,
                    cpp2=-src.cpp2,
                    ei=-src.ei,
                    rpp=-src.rpp,
                    group_rrsp=-src.group_rrsp,
                    union_dues=-src.union_dues,
                    charitable_donations=-src.charitable_donations,
                    other_deductions=-src.other_deductions,
                    net=-src.net,
                    employer_cpp=-src.employer_cpp,
                    employer_cpp2=-src.employer_cpp2,
                    employer_ei=-src.employer_ei,
                    qpip=-src.qpip,
                    employer_qpip=-src.employer_qpip,
                    td1_federal_claim_code=src.td1_federal_claim_code,
                    td1_provincial_claim_code=src.td1_provincial_claim_code,
                    province_of_employment=src.province_of_employment,
                    qpip_insurable_earnings=(
                        None
                        if src.qpip_insurable_earnings is None
                        else -src.qpip_insurable_earnings
                    ),
                    cpp_pensionable_earnings=(
                        None
                        if src.cpp_pensionable_earnings is None
                        else -src.cpp_pensionable_earnings
                    ),
                    ei_insurable_earnings=(
                        None if src.ei_insurable_earnings is None else -src.ei_insurable_earnings
                    ),
                )
                _insert_line(conn, reversal)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info(
        "pay_run_reversal_created",
        pay_run_id=run_id,
        source_run_id=source_run_id,
        pay_date=target_date.isoformat(),
    )
    run = get_run(run_id, db_path=db_path)
    if run is None:  # pragma: no cover - internal invariant
        raise PayRunServiceError("reversing pay_run vanished immediately after creation")
    return run


def get_run(pay_run_id: int, *, db_path: Path | str | None = None) -> PayRun | None:
    """Return the pay run with ``pay_run_id``, or ``None`` if not present."""
    with connect(db_path) as conn:
        return _get_run_conn(conn, pay_run_id)


def list_runs(*, db_path: Path | str | None = None) -> list[PayRun]:
    """Return all pay runs, most recent pay date first."""
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_PAY_RUN_COLUMNS} FROM pay_run ORDER BY pay_date DESC, id DESC",
        )
    return [PayRun.from_row(row) for row in rows]


def get_lines(pay_run_id: int, *, db_path: Path | str | None = None) -> list[PayLine]:
    """Return the lines of ``pay_run_id`` (ordered by id)."""
    with connect(db_path) as conn:
        return _get_lines_conn(conn, pay_run_id)


def get_benefit_inputs(
    pay_run_id: int, *, db_path: Path | str | None = None
) -> dict[int, list[BenefitInput]]:
    """Return the operator-entered benefits of a run's lines, keyed by employee id.

    Reconstructs each line's :class:`~payette.models.benefit.BenefitInput` list from
    the persisted ``pay_benefit`` rows (type + amount — the operator's input; the
    CRA treatment is re-derived on the next compute). Used to repopulate the pay-run
    dialog when an existing draft is reopened, so a recompute reproduces the same
    benefits instead of silently dropping them.

    Args:
        pay_run_id: The run whose line benefits to load.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A mapping of employee id to the benefits entered for that employee on this
        run. Employees with no benefits are absent from the mapping.
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            "SELECT l.employee_id AS employee_id, b.benefit_type AS benefit_type, "
            "b.amount AS amount "
            "FROM pay_benefit b JOIN pay_line l ON b.pay_line_id = l.id "
            "WHERE l.pay_run_id = ? ORDER BY l.employee_id ASC, b.id ASC",
            (pay_run_id,),
        )
    benefits: dict[int, list[BenefitInput]] = {}
    for row in rows:
        benefits.setdefault(row["employee_id"], []).append(
            BenefitInput(benefit_type=BenefitType(row["benefit_type"]), amount=row["amount"])
        )
    return benefits


class RunTotals(BaseModel):
    """Aggregate employee- and employer-side totals for one pay run.

    Sums every line of a run: the employee-side earnings/withholdings and the
    employer-side CPP/CPP2/EI that the remittance path owes. Used
    by the pay-run view to surface the employer-side figures and by later
    remittance work. All values are :class:`~decimal.Decimal`, summed in
    Python. The model is frozen.

    Attributes:
        gross: Total base gross across lines.
        bonus: Total bonus/retroactive pay.
        income_tax: Total income tax withheld (federal + provincial).
        cpp: Total employee CPP.
        cpp2: Total employee CPP2.
        ei: Total employee EI.
        rpp: Total RPP withheld.
        union_dues: Total union dues.
        other_deductions: Total other deductions.
        net: Total net pay.
        employer_cpp: Total employer CPP contribution.
        employer_cpp2: Total employer CPP2 contribution.
        employer_ei: Total employer EI premium.
    """

    model_config = ConfigDict(frozen=True)

    gross: Decimal = Decimal("0")
    bonus: Decimal = Decimal("0")
    income_tax: Decimal = Decimal("0")
    cpp: Decimal = Decimal("0")
    cpp2: Decimal = Decimal("0")
    ei: Decimal = Decimal("0")
    rpp: Decimal = Decimal("0")
    union_dues: Decimal = Decimal("0")
    other_deductions: Decimal = Decimal("0")
    net: Decimal = Decimal("0")
    employer_cpp: Decimal = Decimal("0")
    employer_cpp2: Decimal = Decimal("0")
    employer_ei: Decimal = Decimal("0")


def totals_from_lines(lines: list[PayLine]) -> RunTotals:
    """Sum a run's lines into a :class:`RunTotals` (pure; no I/O).

    Args:
        lines: The pay lines to aggregate.

    Returns:
        The aggregate :class:`RunTotals`; an all-zero total for an empty list.
    """
    total = {
        "gross": Decimal("0"),
        "bonus": Decimal("0"),
        "income_tax": Decimal("0"),
        "cpp": Decimal("0"),
        "cpp2": Decimal("0"),
        "ei": Decimal("0"),
        "rpp": Decimal("0"),
        "union_dues": Decimal("0"),
        "other_deductions": Decimal("0"),
        "net": Decimal("0"),
        "employer_cpp": Decimal("0"),
        "employer_cpp2": Decimal("0"),
        "employer_ei": Decimal("0"),
    }
    for line in lines:
        total["gross"] += line.gross
        total["bonus"] += line.bonus
        total["income_tax"] += line.federal_tax + line.provincial_tax
        total["cpp"] += line.cpp
        total["cpp2"] += line.cpp2
        total["ei"] += line.ei
        total["rpp"] += line.rpp
        total["union_dues"] += line.union_dues
        total["other_deductions"] += line.other_deductions
        total["net"] += line.net
        total["employer_cpp"] += line.employer_cpp
        total["employer_cpp2"] += line.employer_cpp2
        total["employer_ei"] += line.employer_ei
    return RunTotals(**total)


def run_totals(pay_run_id: int, *, db_path: Path | str | None = None) -> RunTotals:
    """Return the aggregate employee- and employer-side totals for a run.

    Args:
        pay_run_id: The run to aggregate.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The aggregate :class:`RunTotals` (all-zero if the run has no lines).
    """
    with connect(db_path) as conn:
        return totals_from_lines(_get_lines_conn(conn, pay_run_id))
