# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Source-deduction remittance computation and tracking.

Computes what the employer owes the CRA per **remittance period** over its
**finalized native** pay lines, and tracks each period's pending/remitted status.
The owed amount for a period is::

    total = Σ income tax (fed+prov)
          + Σ employee CPP  + Σ employer CPP
          + Σ employee CPP2 + Σ employer CPP2
          + Σ employee EI   + Σ employer EI

**Quebec lines are the exception.** For a line whose ``province_of_employment`` is
``'QC'`` the stored ``provincial_tax`` is Quebec income tax and ``cpp``/``cpp2``
carry QPP/QPP2 — all of which belong to **Revenu Québec** and are claimed by
:mod:`payette.services.rq_remittances` (which filters to ``'QC'``). To avoid
double-remitting, a QC line contributes to the CRA total **only** its federal
income tax and its EI (employee **and** employer): EI is a federal premium every
province pays to the CRA, including Quebec (at the reduced Quebec rate). QC
provincial tax, QPP, and QPP2 are therefore excluded from the CRA remittance. For
every non-Quebec line all components count, unchanged.

The employer CPP/CPP2/EI figures are read straight from the stored ``pay_line``
employer columns (``employer_cpp`` = employee CPP, ``employer_cpp2`` = employee
CPP2, ``employer_ei`` = employee EI x 1.4), which the pay-run path already
computed and CRA-rounded. Every sum is done in :class:`~decimal.Decimal`
in Python — never via SQL ``SUM`` on the TEXT money columns.

Imported (transcribed historical) lines are **excluded by default** — those
periods were already remitted, so they are informational only. Only
``pay_run.origin = 'native'`` /
``pay_run.status = 'finalized'`` lines contribute.

Remitter frequency (period boundaries + due dates)
--------------------------------------------------
The CRA assigns each employer a remitter type that sets how often it remits and
when each remittance is due (CRA T4001 *Employers' Guide — Payroll Deductions and
Remittances*, "Remitting source deductions"). v1 covers the two frequencies a
single small employer typically has:

* **Regular (monthly)** — one period per calendar month; due by the **15th day of
  the month after** the month the remuneration was paid.
* **Quarterly** — periods Jan-Mar, Apr-Jun, Jul-Sep, Oct-Dec; due by the **15th
  of the month after the quarter ends** (Apr 15, Jul 15, Oct 15, and Jan 15 of
  the following year for Q4).

The two **accelerated** thresholds (Threshold 1: twice monthly; Threshold 2: up
to four times a month, due within three working days) apply to larger employers
and are flagged as future work (:class:`UnsupportedRemitterFrequencyError`) — the
three-working-day rule additionally needs a statutory-holiday calendar this
release does not carry — no invented dates.

Due dates are the **statutory** dates. The CRA treats a remittance as on time if
received the next business day when a due date lands on a weekend or public
holiday; that grace is noted for the operator but not applied here (it would need
a holiday source). The remittance period is keyed off the **pay date** (when the
remuneration is paid), which is what the CRA bases remitting on.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from payette.db import connect, execute, fetch_all
from payette.holidays import add_working_days, next_business_day
from payette.logging import get_logger
from payette.models.remittance import REMITTANCE_STATUSES, Remittance
from payette.services.remittance_common import (
    delete_stale_pending_periods,
    fifteenth_of_next_month,
    last_day_of_month,
    parse_decimal,
    tenth_of_next_month,
    transaction,
    upsert_period_row,
)

_logger = get_logger("payette.services.remittances")

# The CRA remitter frequencies Payette computes (T4001 Rev.25). ``monthly`` == the
# CRA "regular" remitter; ``quarterly`` == the quarterly remitter; ``threshold_1``
# / ``threshold_2`` are the accelerated remitters (AMWA $25,000-$99,999.99 and
# ≥ $100,000 two calendar years ago, respectively).
RemitterFrequency = Literal["monthly", "quarterly", "threshold_1", "threshold_2"]

MONTHLY: RemitterFrequency = "monthly"
QUARTERLY: RemitterFrequency = "quarterly"
THRESHOLD_1: RemitterFrequency = "threshold_1"
THRESHOLD_2: RemitterFrequency = "threshold_2"

_SUPPORTED_FREQUENCIES: tuple[RemitterFrequency, ...] = (
    MONTHLY,
    QUARTERLY,
    THRESHOLD_1,
    THRESHOLD_2,
)

# Free-text ``employer.remitter_type`` spellings mapped to a frequency. Matched
# case-insensitively after stripping, so the operator can store a human label
# ("Regular", "Quarterly", "Threshold 1") and Payette resolves it. A bare
# "accelerated" is deliberately NOT mapped — it is ambiguous between the two
# accelerated tiers, so the resolver asks the operator to name the threshold.
_REMITTER_TYPE_ALIASES: dict[str, RemitterFrequency] = {
    "monthly": MONTHLY,
    "regular": MONTHLY,
    "regular monthly": MONTHLY,
    "quarterly": QUARTERLY,
    "quarter": QUARTERLY,
    "threshold 1": THRESHOLD_1,
    "threshold1": THRESHOLD_1,
    "threshold_1": THRESHOLD_1,
    "accelerated 1": THRESHOLD_1,
    "accelerated threshold 1": THRESHOLD_1,
    "threshold 2": THRESHOLD_2,
    "threshold2": THRESHOLD_2,
    "threshold_2": THRESHOLD_2,
    "accelerated 2": THRESHOLD_2,
    "accelerated threshold 2": THRESHOLD_2,
}


# ── Errors ──────────────────────────────────────────────────────────────────


class RemittanceServiceError(Exception):
    """Base class for remittance-service errors."""


class UnsupportedRemitterFrequencyError(RemittanceServiceError):
    """Raised for a remitter type Payette cannot resolve to a frequency.

    A blank value, a bare ambiguous ``"accelerated"`` (which does not say which
    threshold), or any unrecognised value raises here so the operator picks a
    supported frequency explicitly rather than getting a silent wrong answer.
    Monthly, quarterly, Threshold 1, and Threshold 2 are supported.
    """


# ── Remittance period arithmetic ────────────────────────────────────────────


def resolve_frequency(remitter_type: str | None) -> RemitterFrequency:
    """Map an ``employer.remitter_type`` label to a supported frequency.

    Args:
        remitter_type: The stored free-text remitter label, or ``None``.

    Returns:
        The matching :data:`RemitterFrequency`.

    Raises:
        UnsupportedRemitterFrequencyError: If the value is blank, is a bare
            ambiguous "accelerated" (tier unspecified), or is unrecognised.
    """
    key = (remitter_type or "").strip().lower()
    if not key:
        raise UnsupportedRemitterFrequencyError(
            "No remitter type is set on the employer profile; choose a remittance "
            "frequency (monthly, quarterly, threshold 1, or threshold 2)"
        )
    if key in _REMITTER_TYPE_ALIASES:
        return _REMITTER_TYPE_ALIASES[key]
    if key == "accelerated":
        raise UnsupportedRemitterFrequencyError(
            "Accelerated remitter is ambiguous; specify 'threshold 1' (AMWA "
            "$25,000-$99,999.99) or 'threshold 2' (AMWA $100,000 or more)"
        )
    raise UnsupportedRemitterFrequencyError(
        f"Unrecognised remitter type {remitter_type!r}; choose monthly, quarterly, "
        "threshold 1, or threshold 2"
    )


class RemittancePeriod(BaseModel):
    """A single remittance period's identity, bounds, and due date.

    Frozen. Pure calendar arithmetic — no money, no I/O. ``period_start`` and
    ``period_end`` are the inclusive first/last calendar days of the period;
    ``label`` is unique within a tax year.

    Attributes:
        tax_year: The calendar year the period falls in.
        frequency: The remitter frequency that produced the period.
        label: The period identifier — ``"2026-03"`` (monthly), ``"2026-Q1"``
            (quarterly), ``"2026-03-1"``/``"2026-03-2"`` (Threshold 1, two per
            month), ``"2026-03-1".."2026-03-4"`` (Threshold 2, four per month).
        period_start: Inclusive first day of the period.
        period_end: Inclusive last day of the period.
        due_date: The CRA remittance due date, already rolled to the next business
            day if the statutory date lands on a weekend or CRA public holiday
            (T4001 next-business-day rule).
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    frequency: RemitterFrequency
    label: str
    period_start: date
    period_end: date
    due_date: date


def _monthly_period(tax_year: int, month: int) -> RemittancePeriod:
    """Build the monthly (regular) remittance period for ``month`` (1-12)."""
    return RemittancePeriod(
        tax_year=tax_year,
        frequency=MONTHLY,
        label=f"{tax_year}-{month:02d}",
        period_start=date(tax_year, month, 1),
        period_end=last_day_of_month(tax_year, month),
        due_date=next_business_day(fifteenth_of_next_month(tax_year, month)),
    )


def _quarterly_period(tax_year: int, quarter: int) -> RemittancePeriod:
    """Build the quarterly remittance period for ``quarter`` (1-4)."""
    first_month = (quarter - 1) * 3 + 1
    last_month = first_month + 2
    return RemittancePeriod(
        tax_year=tax_year,
        frequency=QUARTERLY,
        label=f"{tax_year}-Q{quarter}",
        period_start=date(tax_year, first_month, 1),
        period_end=last_day_of_month(tax_year, last_month),
        due_date=next_business_day(fifteenth_of_next_month(tax_year, last_month)),
    )


def _threshold1_period(tax_year: int, month: int, half: int) -> RemittancePeriod:
    """Build a Threshold-1 accelerated period (``half`` 1 = days 1-15, 2 = 16-end).

    T4001: amounts deducted in the first 15 days are due the 25th of the same
    month; amounts deducted from the 16th to month-end are due the 10th of the
    following month. Each due date rolls to the next business day.
    """
    if half == 1:
        start = date(tax_year, month, 1)
        end = date(tax_year, month, 15)
        due = date(tax_year, month, 25)
    else:
        start = date(tax_year, month, 16)
        end = last_day_of_month(tax_year, month)
        due = tenth_of_next_month(tax_year, month)
    return RemittancePeriod(
        tax_year=tax_year,
        frequency=THRESHOLD_1,
        label=f"{tax_year}-{month:02d}-{half}",
        period_start=start,
        period_end=end,
        due_date=next_business_day(due),
    )


# Threshold-2 sub-monthly period boundaries (T4001): the 1st-7th, 8th-14th,
# 15th-21st, and 22nd-to-month-end. ``None`` end marks "last day of the month".
_THRESHOLD_2_BOUNDS: tuple[tuple[int, int | None], ...] = (
    (1, 7),
    (8, 14),
    (15, 21),
    (22, None),
)


def _threshold2_period(tax_year: int, month: int, index: int) -> RemittancePeriod:
    """Build a Threshold-2 accelerated period (``index`` 1-4 within ``month``).

    T4001: remittance is due the **third working day** (excluding Saturdays,
    Sundays, and public holidays) after the end of each of the four sub-monthly
    periods.
    """
    start_day, end_day = _THRESHOLD_2_BOUNDS[index - 1]
    start = date(tax_year, month, start_day)
    end = last_day_of_month(tax_year, month) if end_day is None else date(tax_year, month, end_day)
    return RemittancePeriod(
        tax_year=tax_year,
        frequency=THRESHOLD_2,
        label=f"{tax_year}-{month:02d}-{index}",
        period_start=start,
        period_end=end,
        due_date=add_working_days(end, 3),
    )


def periods_for_year(tax_year: int, frequency: RemitterFrequency) -> list[RemittancePeriod]:
    """Return every remittance period of ``tax_year`` for ``frequency``.

    Args:
        tax_year: The calendar year.
        frequency: A supported remitter frequency.

    Returns:
        The ordered list of periods: 12 monthly, 4 quarterly, 24 Threshold 1
        (two per month), or 48 Threshold 2 (four per month).

    Raises:
        UnsupportedRemitterFrequencyError: If ``frequency`` is not supported.
    """
    if frequency == MONTHLY:
        return [_monthly_period(tax_year, month) for month in range(1, 13)]
    if frequency == QUARTERLY:
        return [_quarterly_period(tax_year, quarter) for quarter in range(1, 5)]
    if frequency == THRESHOLD_1:
        return [
            _threshold1_period(tax_year, month, half) for month in range(1, 13) for half in (1, 2)
        ]
    if frequency == THRESHOLD_2:
        return [
            _threshold2_period(tax_year, month, index)
            for month in range(1, 13)
            for index in (1, 2, 3, 4)
        ]
    raise UnsupportedRemitterFrequencyError(f"Unsupported remitter frequency {frequency!r}")


def period_for_pay_date(pay_date: date, frequency: RemitterFrequency) -> RemittancePeriod:
    """Return the remittance period a ``pay_date`` falls in for ``frequency``.

    Args:
        pay_date: The date remuneration was paid.
        frequency: A supported remitter frequency.

    Returns:
        The :class:`RemittancePeriod` containing ``pay_date``.

    Raises:
        UnsupportedRemitterFrequencyError: If ``frequency`` is not supported.
    """
    if frequency == MONTHLY:
        return _monthly_period(pay_date.year, pay_date.month)
    if frequency == QUARTERLY:
        quarter = (pay_date.month - 1) // 3 + 1
        return _quarterly_period(pay_date.year, quarter)
    if frequency == THRESHOLD_1:
        half = 1 if pay_date.day <= 15 else 2
        return _threshold1_period(pay_date.year, pay_date.month, half)
    if frequency == THRESHOLD_2:
        index = next(
            i
            for i, (start, end) in enumerate(_THRESHOLD_2_BOUNDS, start=1)
            if pay_date.day >= start and (end is None or pay_date.day <= end)
        )
        return _threshold2_period(pay_date.year, pay_date.month, index)
    raise UnsupportedRemitterFrequencyError(f"Unsupported remitter frequency {frequency!r}")


# ── Per-period aggregation ──────────────────────────────────────────────────


class RemittanceSummary(BaseModel):
    """One remittance period's computed figures plus its tracking status.

    Frozen. Combines the :class:`RemittancePeriod` with the Decimal totals summed
    over the period's finalized native lines and the current pending/remitted
    status. ``run_count``/``line_count`` are shown so the operator can see how
    much activity a period covers. All money is :class:`~decimal.Decimal`.

    Attributes:
        period: The remittance period this summary is for.
        total_tax: Total income tax withheld (federal + provincial).
        cpp_employee: Total employee CPP.
        cpp_employer: Total employer CPP (equals ``cpp_employee``).
        cpp2_employee: Total employee CPP2.
        cpp2_employer: Total employer CPP2 (equals ``cpp2_employee``).
        ei_employee: Total employee EI.
        ei_employer: Total employer EI (employee EI x 1.4).
        total_remittance: Sum of the seven amounts — the amount owed the CRA.
        run_count: Number of finalized native runs contributing to the period.
        line_count: Number of native lines contributing to the period.
        status: ``"pending"`` or ``"remitted"``.
    """

    model_config = ConfigDict(frozen=True)

    period: RemittancePeriod
    total_tax: Decimal = Decimal("0")
    cpp_employee: Decimal = Decimal("0")
    cpp_employer: Decimal = Decimal("0")
    cpp2_employee: Decimal = Decimal("0")
    cpp2_employer: Decimal = Decimal("0")
    ei_employee: Decimal = Decimal("0")
    ei_employer: Decimal = Decimal("0")
    total_remittance: Decimal = Decimal("0")
    run_count: int = 0
    line_count: int = 0
    status: str = "pending"


class _PeriodAccumulator:
    """Mutable per-period running totals used while aggregating lines."""

    __slots__ = (
        "cpp2_employee",
        "cpp2_employer",
        "cpp_employee",
        "cpp_employer",
        "ei_employee",
        "ei_employer",
        "line_count",
        "run_ids",
        "total_tax",
    )

    def __init__(self) -> None:
        self.total_tax = Decimal("0")
        self.cpp_employee = Decimal("0")
        self.cpp_employer = Decimal("0")
        self.cpp2_employee = Decimal("0")
        self.cpp2_employer = Decimal("0")
        self.ei_employee = Decimal("0")
        self.ei_employer = Decimal("0")
        self.run_ids: set[int] = set()
        self.line_count = 0


# The finalized-line projection the aggregation reads. ``province_of_employment``
# is projected so the accumulation can exclude Quebec provincial tax / QPP / QPP2,
# which are remitted to Revenu Québec instead of the CRA (see module docstring).
#
# Two variants share the same SELECT/FROM/ORDER; only the origin filter differs:
#
# * default: ``pr.origin = 'native' AND pl.origin = 'native'`` — imported
#   periods were already remitted, so imported lines are excluded (and the doubled
#   pl/pr constraint is defence in depth so an imported line on a native run can
#   never leak in);
# * include-imported (an explicit opt-in): the origin filter is dropped so the
#   transcribed imported employee-side deductions are summed too. Imported lines
#   carry no employer-side amounts (never recomputed), so no employer
#   CPP/EI match is added for them; only the ``status = 'finalized'`` gate remains.
_LINE_SELECT = (
    "SELECT pr.id AS run_id, pr.pay_date, pl.province_of_employment, "
    "pl.federal_tax, pl.provincial_tax, pl.cpp, pl.cpp2, pl.ei, "
    "pl.employer_cpp, pl.employer_cpp2, pl.employer_ei "
    "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
)
_LINE_ORDER = "ORDER BY pr.pay_date ASC, pl.id ASC"
_LINE_QUERY = (
    _LINE_SELECT
    + "WHERE pr.origin = 'native' AND pr.status = 'finalized' AND pl.origin = 'native' "
    "AND pr.pay_date >= ? AND pr.pay_date <= ? " + _LINE_ORDER
)
_LINE_QUERY_INCLUDE_IMPORTED = (
    _LINE_SELECT + "WHERE pr.status = 'finalized' "
    "AND pr.pay_date >= ? AND pr.pay_date <= ? " + _LINE_ORDER
)


def compute_remittances(
    tax_year: int,
    frequency: RemitterFrequency,
    *,
    include_imported: bool = False,
    db_path: Path | str | None = None,
) -> list[RemittanceSummary]:
    """Aggregate remittances by period over ``tax_year``'s finalized lines.

    Groups every finalized native pay line paid in ``tax_year`` into its
    remittance period (by pay date) and sums the seven components in
    :class:`~decimal.Decimal`. Only periods with at least one contributing line
    are returned (an empty period owes nothing), ordered by period start. The
    ``status`` on each summary is the default ``"pending"``; use
    :func:`refresh_remittances` to merge the persisted status.

    Args:
        tax_year: The calendar year to aggregate.
        frequency: The remitter frequency setting the period boundaries.
        include_imported: When ``False`` (the default) only finalized
            **native** lines contribute — imported periods were already remitted.
            When ``True`` (an explicit opt-in) finalized **imported** lines are
            summed too, using their transcribed employee-side figures; imported
            lines carry no employer-side amounts (never recomputed), so
            no employer CPP/EI match is added for them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The per-period :class:`RemittanceSummary` list (imported lines excluded
        unless ``include_imported`` is set).

    Raises:
        UnsupportedRemitterFrequencyError: If ``frequency`` is not supported.
    """
    if frequency not in _SUPPORTED_FREQUENCIES:
        raise UnsupportedRemitterFrequencyError(f"Unsupported remitter frequency {frequency!r}")

    query = _LINE_QUERY_INCLUDE_IMPORTED if include_imported else _LINE_QUERY
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            query,
            (f"{tax_year}-01-01", f"{tax_year}-12-31"),
        )

    accumulators: dict[str, _PeriodAccumulator] = {}
    periods: dict[str, RemittancePeriod] = {}
    for row in rows:
        pay_date = date.fromisoformat(str(row["pay_date"]))
        period = period_for_pay_date(pay_date, frequency)
        acc = accumulators.get(period.label)
        if acc is None:
            acc = _PeriodAccumulator()
            accumulators[period.label] = acc
            periods[period.label] = period
        # Federal income tax and EI (employee + employer) always count toward the
        # CRA remittance, for every province — Quebec pays reduced-rate federal EI
        # to the CRA as well (R1).
        acc.total_tax += parse_decimal(row["federal_tax"])
        acc.ei_employee += parse_decimal(row["ei"])
        acc.ei_employer += parse_decimal(row["employer_ei"])
        if str(row["province_of_employment"]) != "QC":
            # Provincial income tax and CPP/CPP2 (employee + employer) count only
            # for non-Quebec lines. On a QC line these carry Quebec income tax and
            # QPP/QPP2, which Revenu Québec collects (rq_remittances.py), so they
            # are excluded here to avoid double-remitting (R1).
            acc.total_tax += parse_decimal(row["provincial_tax"])
            acc.cpp_employee += parse_decimal(row["cpp"])
            acc.cpp_employer += parse_decimal(row["employer_cpp"])
            acc.cpp2_employee += parse_decimal(row["cpp2"])
            acc.cpp2_employer += parse_decimal(row["employer_cpp2"])
        acc.run_ids.add(int(row["run_id"]))
        acc.line_count += 1

    summaries: list[RemittanceSummary] = []
    for label, acc in accumulators.items():
        total = (
            acc.total_tax
            + acc.cpp_employee
            + acc.cpp_employer
            + acc.cpp2_employee
            + acc.cpp2_employer
            + acc.ei_employee
            + acc.ei_employer
        )
        summaries.append(
            RemittanceSummary(
                period=periods[label],
                total_tax=acc.total_tax,
                cpp_employee=acc.cpp_employee,
                cpp_employer=acc.cpp_employer,
                cpp2_employee=acc.cpp2_employee,
                cpp2_employer=acc.cpp2_employer,
                ei_employee=acc.ei_employee,
                ei_employer=acc.ei_employer,
                total_remittance=total,
                run_count=len(acc.run_ids),
                line_count=acc.line_count,
            )
        )
    summaries.sort(key=lambda s: s.period.period_start)
    return summaries


# ── Persistence + status tracking ───────────────────────────────────────────

# The ``remittance`` money columns written by the upsert, in a fixed order.
_REMITTANCE_MONEY_FIELDS: tuple[str, ...] = (
    "total_tax",
    "cpp_employee",
    "cpp_employer",
    "cpp2_employee",
    "cpp2_employer",
    "ei_employee",
    "ei_employer",
    "total_remittance",
)

_REMITTANCE_COLUMNS = (
    "id, tax_year, period_label, due_date, " + ", ".join(_REMITTANCE_MONEY_FIELDS) + ", status"
)


def _upsert_summary(conn: sqlite3.Connection, summary: RemittanceSummary) -> None:
    """Upsert one period's figures, preserving the operator's status mark.

    A new period inserts with the default ``pending`` status; an existing period
    updates only its money/due-date columns via ``ON CONFLICT`` so a prior
    ``remitted`` mark survives a recomputation. Requires the
    ``idx_remittance_period`` unique index (migration 0002).
    """
    upsert_period_row(
        conn,
        table="remittance",
        money_fields=_REMITTANCE_MONEY_FIELDS,
        tax_year=summary.period.tax_year,
        period_label=summary.period.label,
        due_date=summary.period.due_date,
        money_values=[str(getattr(summary, field)) for field in _REMITTANCE_MONEY_FIELDS],
    )


def list_remittances(tax_year: int, *, db_path: Path | str | None = None) -> list[Remittance]:
    """Return the persisted remittance rows for ``tax_year``, ordered by due date.

    Args:
        tax_year: The calendar year.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The stored :class:`~payette.models.remittance.Remittance` rows.
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_REMITTANCE_COLUMNS} FROM remittance WHERE tax_year = ? "
            "ORDER BY due_date ASC, period_label ASC",
            (tax_year,),
        )
    return [Remittance.from_row(row) for row in rows]


def refresh_remittances(
    tax_year: int,
    frequency: RemitterFrequency,
    *,
    include_imported: bool = False,
    db_path: Path | str | None = None,
) -> list[RemittanceSummary]:
    """Recompute ``tax_year``'s remittances, persist them, and merge status.

    Computes the per-period summaries (:func:`compute_remittances`), upserts each
    into the ``remittance`` table preserving any existing pending/remitted mark,
    then returns the summaries with their persisted status attached. This is the
    method the remittance view calls on open and after a year/frequency change.

    Args:
        tax_year: The calendar year to refresh.
        frequency: The remitter frequency.
        include_imported: Forwarded to :func:`compute_remittances` — an explicit
            opt-in to include finalized imported entries (default ``False`` keeps
            the native-only behaviour).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The per-period :class:`RemittanceSummary` list, status-merged, ordered by
        period start.
    """
    summaries = compute_remittances(
        tax_year, frequency, include_imported=include_imported, db_path=db_path
    )

    with connect(db_path) as conn, transaction(conn):
        for summary in summaries:
            _upsert_summary(conn, summary)
        # Reconcile the table to the computed truth: drop rows for periods that no
        # longer have activity (e.g. after a reversing adjustment) — but only while
        # still pending; a remitted mark is preserved.
        delete_stale_pending_periods(
            conn,
            table="remittance",
            tax_year=tax_year,
            kept_labels=[summary.period.label for summary in summaries],
        )

    statuses = {row.period_label: row.status for row in list_remittances(tax_year, db_path=db_path)}
    merged = [
        summary.model_copy(update={"status": statuses.get(summary.period.label, "pending")})
        for summary in summaries
    ]
    _logger.info(
        "remittances_refreshed",
        tax_year=tax_year,
        frequency=frequency,
        period_count=len(merged),
    )
    return merged


def set_remittance_status(
    tax_year: int,
    period_label: str,
    status: str,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Set the pending/remitted status of one persisted remittance period.

    Args:
        tax_year: The period's tax year.
        period_label: The period's label (e.g. ``"2026-03"``).
        status: One of :data:`~payette.models.remittance.REMITTANCE_STATUSES`.
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ValueError: If ``status`` is not a tracked status.
        RemittanceServiceError: If no such period is stored (refresh it first).
    """
    if status not in REMITTANCE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(REMITTANCE_STATUSES)}")

    with connect(db_path) as conn, transaction(conn):
        cursor = execute(
            conn,
            "UPDATE remittance SET status = ? WHERE tax_year = ? AND period_label = ?",
            (status, tax_year, period_label),
        )
        if cursor.rowcount == 0:
            raise RemittanceServiceError(
                f"No remittance period {period_label!r} in {tax_year}; refresh first"
            )

    _logger.info(
        "remittance_status_set",
        tax_year=tax_year,
        period_label=period_label,
        status=status,
    )
