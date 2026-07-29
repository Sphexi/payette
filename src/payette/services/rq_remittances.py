# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Revenu Québec periodic-remittance computation and tracking.

The Quebec parallel to :mod:`payette.services.remittances`. Computes what an
employer with Quebec employees owes **Revenu Québec** per remittance period over
its **finalized native QC** pay lines, and tracks each period's pending/remitted
status. A single RQ periodic remittance (form TPZ-1015.R) combines, for the
period (Revenu Québec **TP-1015.G**, "Guide for Employers")::

    total = Σ Québec income tax withheld
          + Σ employee QPP  + Σ employer QPP    (employer QPP  = employee QPP)
          + Σ employee QPP2 + Σ employer QPP2   (employer QPP2 = employee QPP2)
          + Σ employee QPIP + Σ employer QPIP   (own rates, stored per line)
          + FSS (health-services fund, employer-only, operator-configured rate)

For a Quebec pay line the stored columns carry the Quebec figures: the QC engine
writes QPP into ``cpp``, QPP2 into ``cpp2``, the Quebec income tax
into ``provincial_tax``, and the QPIP premiums into ``qpip`` (employee) and
``employer_qpip`` (employer). Employer QPP/QPP2 equal the employee amounts, so
they are taken from ``cpp``/``cpp2`` directly. Every sum is done in
:class:`~decimal.Decimal` in Python.

FSS (health-services fund) — operator-configured rate (Collect, not Calc)
-------------------------------------------------------------------------
The FSS employer-contribution rate slides with total payroll and sector. Only the
**floor** rates (**1.65%** services/other, **1.25%** primary & manufacturing, for
total payroll ≤ **$1,000,000**), the **ceiling** (**4.26%** at ≥ **$7,800,000**),
and the **thresholds** ($1M / $7.8M) are RQ-confirmed for 2026; the sliding
interpolation between them is **not** RQ-verbatim (secondary source), so Payette
never computes it. Instead the operator enters their FSS rate
(``fss_rate`` app setting — the rate Revenu Québec issues them), and FSS =
``fss_rate / 100`` times the FSS-subject QC payroll (sum of gross + bonus on QC
native lines). When ``fss_rate`` is unset, FSS is 0 and the view surfaces a "set
your FSS rate" note.

Out of the periodic tracker (documented, not computed here): the **labour-
standards contribution (CNT, 0.06%)** and the **workforce-skills contribution
(WSDRF, 1% of payroll over $2,000,000)** are year-end RL-1-Summary items, and
**CNESST** (occupational health & safety) is a separate filing to a different
body — none belong in the TPZ-1015.R periodic remittance.

Remitter frequency (period boundaries + due dates)
--------------------------------------------------
The RQ remitter frequency is **operator-selected** (mapped from the employer's
``rq_remitter_type``), exactly like the CRA path — never auto-derived from the
average-monthly-withholding thresholds, whose figures are not RQ-verbatim.
The five RQ frequencies and their due-date rules (TP-1015.G / RQ
"Frequency of Remittances") are:

* **annual** — one period; due **January 15** of the following year.
* **quarterly** — calendar quarters; due the **15th of the month after** each
  quarter ends (Apr 15, Jul 15, Oct 15, Jan 15).
* **monthly** — one period per calendar month; due the **15th of the following
  month**.
* **twice-monthly** — days 1-15 due the **25th of the same month**; days 16-end
  due the **10th of the following month**.
* **weekly** — sub-periods ending the 7th/14th/21st/last of the month; each due
  the **3rd working day** after the sub-period ends.

Every due date rolls forward to the next business day when the statutory date
lands on a Saturday, Sunday, or **Quebec** statutory holiday — using the Quebec
holiday view (``for_quebec=True``), which **includes Saint-Jean-Baptiste (June
24)** and **excludes the Civic Holiday**, unlike the CRA path. The app computes
figures only — it never moves money.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from payette.db import connect, execute, fetch_all
from payette.holidays import add_working_days, next_business_day
from payette.logging import get_logger
from payette.models.rq_remittance import RQ_REMITTANCE_STATUSES, RqRemittance
from payette.services.remittance_common import (
    delete_stale_pending_periods,
    fifteenth_of_next_month,
    last_day_of_month,
    parse_decimal,
    tenth_of_next_month,
    transaction,
    upsert_period_row,
)
from payette.services.settings_service import load_app_settings

_logger = get_logger("payette.services.rq_remittances")

# The Revenu Québec remitter frequencies Payette computes (TP-1015.G). All are
# operator-selected via the employer ``rq_remitter_type`` — never derived
# from withholding thresholds).
RqRemitterFrequency = Literal["annual", "quarterly", "monthly", "twice_monthly", "weekly"]

ANNUAL: RqRemitterFrequency = "annual"
QUARTERLY: RqRemitterFrequency = "quarterly"
MONTHLY: RqRemitterFrequency = "monthly"
TWICE_MONTHLY: RqRemitterFrequency = "twice_monthly"
WEEKLY: RqRemitterFrequency = "weekly"

_SUPPORTED_FREQUENCIES: tuple[RqRemitterFrequency, ...] = (
    ANNUAL,
    QUARTERLY,
    MONTHLY,
    TWICE_MONTHLY,
    WEEKLY,
)

# Free-text ``employer.rq_remitter_type`` spellings mapped to a frequency. Matched
# case-insensitively after stripping so the operator can store a human label and
# Payette resolves it.
_RQ_REMITTER_TYPE_ALIASES: dict[str, RqRemitterFrequency] = {
    "annual": ANNUAL,
    "annually": ANNUAL,
    "yearly": ANNUAL,
    "quarterly": QUARTERLY,
    "quarter": QUARTERLY,
    "monthly": MONTHLY,
    "regular": MONTHLY,
    "regular monthly": MONTHLY,
    "twice monthly": TWICE_MONTHLY,
    "twice-monthly": TWICE_MONTHLY,
    "twice_monthly": TWICE_MONTHLY,
    "semi-monthly": TWICE_MONTHLY,
    "semi monthly": TWICE_MONTHLY,
    "semimonthly": TWICE_MONTHLY,
    "weekly": WEEKLY,
    "weekly and more often": WEEKLY,
}

# FSS: quantise to the cent with Revenu Québec's ROUND_HALF_UP.
_CENT = Decimal("0.01")
_HUNDRED = Decimal("100")


# ── Errors ──────────────────────────────────────────────────────────────────


class RqRemittanceServiceError(Exception):
    """Base class for RQ-remittance-service errors."""


class UnsupportedRqRemitterFrequencyError(RqRemittanceServiceError):
    """Raised for an RQ remitter type Payette cannot resolve to a frequency.

    A blank or unrecognised value raises here so the operator picks a supported
    frequency explicitly rather than getting a silent wrong answer:
    annual, quarterly, monthly, twice-monthly, or weekly.
    """


# ── Remittance period arithmetic ────────────────────────────────────────────


def resolve_rq_frequency(rq_remitter_type: str | None) -> RqRemitterFrequency:
    """Map an ``employer.rq_remitter_type`` label to a supported RQ frequency.

    Args:
        rq_remitter_type: The stored free-text RQ remitter label, or ``None``.

    Returns:
        The matching :data:`RqRemitterFrequency`.

    Raises:
        UnsupportedRqRemitterFrequencyError: If the value is blank or unrecognised.
    """
    key = (rq_remitter_type or "").strip().lower()
    if not key:
        raise UnsupportedRqRemitterFrequencyError(
            "No Revenu Québec remitter type is set on the employer profile; choose an "
            "RQ remittance frequency (annual, quarterly, monthly, twice-monthly, or weekly)"
        )
    if key in _RQ_REMITTER_TYPE_ALIASES:
        return _RQ_REMITTER_TYPE_ALIASES[key]
    raise UnsupportedRqRemitterFrequencyError(
        f"Unrecognised Revenu Québec remitter type {rq_remitter_type!r}; choose annual, "
        "quarterly, monthly, twice-monthly, or weekly"
    )


class RqRemittancePeriod(BaseModel):
    """A single RQ remittance period's identity, bounds, and due date.

    Frozen. Pure calendar arithmetic — no money, no I/O. ``period_start`` and
    ``period_end`` are the inclusive first/last calendar days of the period;
    ``label`` is unique within a tax year. Due dates already roll to the next
    business day on the **Quebec** holiday calendar (``for_quebec=True``).

    Attributes:
        tax_year: The calendar year the period falls in.
        frequency: The RQ remitter frequency that produced the period.
        label: The period identifier — ``"2026"`` (annual), ``"2026-Q1"``
            (quarterly), ``"2026-03"`` (monthly), ``"2026-03-1"``/``"2026-03-2"``
            (twice-monthly), ``"2026-03-1".."2026-03-4"`` (weekly).
        period_start: Inclusive first day of the period.
        period_end: Inclusive last day of the period.
        due_date: The Revenu Québec remittance due date, already rolled to the next
            business day on the Quebec calendar if the statutory date lands on a
            weekend or Quebec public holiday.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    frequency: RqRemitterFrequency
    label: str
    period_start: date
    period_end: date
    due_date: date


def _annual_period(tax_year: int) -> RqRemittancePeriod:
    """Build the single annual RQ remittance period; due January 15 next year."""
    return RqRemittancePeriod(
        tax_year=tax_year,
        frequency=ANNUAL,
        label=f"{tax_year}",
        period_start=date(tax_year, 1, 1),
        period_end=date(tax_year, 12, 31),
        due_date=next_business_day(date(tax_year + 1, 1, 15), for_quebec=True),
    )


def _quarterly_period(tax_year: int, quarter: int) -> RqRemittancePeriod:
    """Build the quarterly RQ remittance period for ``quarter`` (1-4)."""
    first_month = (quarter - 1) * 3 + 1
    last_month = first_month + 2
    return RqRemittancePeriod(
        tax_year=tax_year,
        frequency=QUARTERLY,
        label=f"{tax_year}-Q{quarter}",
        period_start=date(tax_year, first_month, 1),
        period_end=last_day_of_month(tax_year, last_month),
        due_date=next_business_day(fifteenth_of_next_month(tax_year, last_month), for_quebec=True),
    )


def _monthly_period(tax_year: int, month: int) -> RqRemittancePeriod:
    """Build the monthly RQ remittance period for ``month`` (1-12)."""
    return RqRemittancePeriod(
        tax_year=tax_year,
        frequency=MONTHLY,
        label=f"{tax_year}-{month:02d}",
        period_start=date(tax_year, month, 1),
        period_end=last_day_of_month(tax_year, month),
        due_date=next_business_day(fifteenth_of_next_month(tax_year, month), for_quebec=True),
    )


def _twice_monthly_period(tax_year: int, month: int, half: int) -> RqRemittancePeriod:
    """Build a twice-monthly RQ period (``half`` 1 = days 1-15, 2 = 16-end).

    TP-1015.G: amounts withheld in the first 15 days are due the 25th of the same
    month; amounts withheld from the 16th to month-end are due the 10th of the
    following month. Each due date rolls to the next Quebec business day.
    """
    if half == 1:
        start = date(tax_year, month, 1)
        end = date(tax_year, month, 15)
        due = date(tax_year, month, 25)
    else:
        start = date(tax_year, month, 16)
        end = last_day_of_month(tax_year, month)
        due = tenth_of_next_month(tax_year, month)
    return RqRemittancePeriod(
        tax_year=tax_year,
        frequency=TWICE_MONTHLY,
        label=f"{tax_year}-{month:02d}-{half}",
        period_start=start,
        period_end=end,
        due_date=next_business_day(due, for_quebec=True),
    )


# Weekly sub-monthly period boundaries (TP-1015.G): the 1st-7th, 8th-14th,
# 15th-21st, and 22nd-to-month-end. ``None`` end marks "last day of the month".
_WEEKLY_BOUNDS: tuple[tuple[int, int | None], ...] = (
    (1, 7),
    (8, 14),
    (15, 21),
    (22, None),
)


def _weekly_period(tax_year: int, month: int, index: int) -> RqRemittancePeriod:
    """Build a weekly RQ period (``index`` 1-4 within ``month``).

    TP-1015.G: a weekly remitter's remittance is due the **third working day**
    (excluding Saturdays, Sundays, and Quebec public holidays) after the end of
    each weekly sub-period ending the 7th/14th/21st/last of the month.
    """
    start_day, end_day = _WEEKLY_BOUNDS[index - 1]
    start = date(tax_year, month, start_day)
    end = last_day_of_month(tax_year, month) if end_day is None else date(tax_year, month, end_day)
    return RqRemittancePeriod(
        tax_year=tax_year,
        frequency=WEEKLY,
        label=f"{tax_year}-{month:02d}-{index}",
        period_start=start,
        period_end=end,
        due_date=add_working_days(end, 3, for_quebec=True),
    )


def periods_for_year(tax_year: int, frequency: RqRemitterFrequency) -> list[RqRemittancePeriod]:
    """Return every RQ remittance period of ``tax_year`` for ``frequency``.

    Args:
        tax_year: The calendar year.
        frequency: A supported RQ remitter frequency.

    Returns:
        The ordered list of periods: 1 annual, 4 quarterly, 12 monthly, 24
        twice-monthly (two per month), or 48 weekly (four per month).

    Raises:
        UnsupportedRqRemitterFrequencyError: If ``frequency`` is not supported.
    """
    if frequency == ANNUAL:
        return [_annual_period(tax_year)]
    if frequency == QUARTERLY:
        return [_quarterly_period(tax_year, quarter) for quarter in range(1, 5)]
    if frequency == MONTHLY:
        return [_monthly_period(tax_year, month) for month in range(1, 13)]
    if frequency == TWICE_MONTHLY:
        return [
            _twice_monthly_period(tax_year, month, half)
            for month in range(1, 13)
            for half in (1, 2)
        ]
    if frequency == WEEKLY:
        return [
            _weekly_period(tax_year, month, index)
            for month in range(1, 13)
            for index in (1, 2, 3, 4)
        ]
    raise UnsupportedRqRemitterFrequencyError(f"Unsupported RQ remitter frequency {frequency!r}")


def period_for_pay_date(pay_date: date, frequency: RqRemitterFrequency) -> RqRemittancePeriod:
    """Return the RQ remittance period a ``pay_date`` falls in for ``frequency``.

    Args:
        pay_date: The date remuneration was paid.
        frequency: A supported RQ remitter frequency.

    Returns:
        The :class:`RqRemittancePeriod` containing ``pay_date``.

    Raises:
        UnsupportedRqRemitterFrequencyError: If ``frequency`` is not supported.
    """
    if frequency == ANNUAL:
        return _annual_period(pay_date.year)
    if frequency == QUARTERLY:
        quarter = (pay_date.month - 1) // 3 + 1
        return _quarterly_period(pay_date.year, quarter)
    if frequency == MONTHLY:
        return _monthly_period(pay_date.year, pay_date.month)
    if frequency == TWICE_MONTHLY:
        half = 1 if pay_date.day <= 15 else 2
        return _twice_monthly_period(pay_date.year, pay_date.month, half)
    if frequency == WEEKLY:
        index = next(
            i
            for i, (start, end) in enumerate(_WEEKLY_BOUNDS, start=1)
            if pay_date.day >= start and (end is None or pay_date.day <= end)
        )
        return _weekly_period(pay_date.year, pay_date.month, index)
    raise UnsupportedRqRemitterFrequencyError(f"Unsupported RQ remitter frequency {frequency!r}")


# ── Per-period aggregation ──────────────────────────────────────────────────


class RqRemittanceSummary(BaseModel):
    """One RQ remittance period's computed figures plus its tracking status.

    Frozen. Combines the :class:`RqRemittancePeriod` with the Decimal totals summed
    over the period's finalized native QC lines and the current pending/remitted
    status. ``run_count``/``line_count`` show how much QC activity a period covers.
    All money is :class:`~decimal.Decimal`.

    Attributes:
        period: The RQ remittance period this summary is for.
        quebec_income_tax: Total Québec income tax withheld.
        qpp_employee: Total employee QPP.
        qpp_employer: Total employer QPP (equals ``qpp_employee``).
        qpp2_employee: Total employee QPP2.
        qpp2_employer: Total employer QPP2 (equals ``qpp2_employee``).
        qpip_employee: Total employee QPIP.
        qpip_employer: Total employer QPIP.
        fss: The health-services-fund employer contribution (0 if no rate is set).
        total_remittance: Sum of all the amounts above — the amount owed RQ.
        run_count: Number of finalized native QC runs contributing to the period.
        line_count: Number of native QC lines contributing to the period.
        status: ``"pending"`` or ``"remitted"``.
    """

    model_config = ConfigDict(frozen=True)

    period: RqRemittancePeriod
    quebec_income_tax: Decimal = Decimal("0")
    qpp_employee: Decimal = Decimal("0")
    qpp_employer: Decimal = Decimal("0")
    qpp2_employee: Decimal = Decimal("0")
    qpp2_employer: Decimal = Decimal("0")
    qpip_employee: Decimal = Decimal("0")
    qpip_employer: Decimal = Decimal("0")
    fss: Decimal = Decimal("0")
    total_remittance: Decimal = Decimal("0")
    run_count: int = 0
    line_count: int = 0
    status: str = "pending"


class _PeriodAccumulator:
    """Mutable per-period running totals used while aggregating QC lines."""

    __slots__ = (
        "fss_base",
        "line_count",
        "qpip_employee",
        "qpip_employer",
        "qpp2_employee",
        "qpp2_employer",
        "qpp_employee",
        "qpp_employer",
        "quebec_income_tax",
        "run_ids",
    )

    def __init__(self) -> None:
        self.quebec_income_tax = Decimal("0")
        self.qpp_employee = Decimal("0")
        self.qpp_employer = Decimal("0")
        self.qpp2_employee = Decimal("0")
        self.qpp2_employer = Decimal("0")
        self.qpip_employee = Decimal("0")
        self.qpip_employer = Decimal("0")
        self.fss_base = Decimal("0")
        self.run_ids: set[int] = set()
        self.line_count = 0


# The finalized-QC-line projection the aggregation reads. Always filtered to
# ``province_of_employment = 'QC'`` (Quebec lines only). ``gross`` and ``bonus``
# feed the FSS-subject payroll base. Two variants share the SELECT/FROM/ORDER;
# only the origin filter differs (mirrors ``services.remittances``):
#
# * default: native/finalized so imported and draft lines never leak in;
# * include-imported (an explicit opt-in): the origin filter is dropped so transcribed
#   imported QC lines are summed too (employer QPIP is 0 on imported lines — never
#   recomputed); the ``status = 'finalized'`` and QC gates remain.
_RQ_LINE_SELECT = (
    "SELECT pr.id AS run_id, pr.pay_date, "
    "pl.provincial_tax, pl.cpp, pl.cpp2, pl.qpip, pl.employer_qpip, pl.gross, pl.bonus "
    "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
)
_RQ_LINE_ORDER = "ORDER BY pr.pay_date ASC, pl.id ASC"
_LINE_QUERY = (
    _RQ_LINE_SELECT
    + "WHERE pr.origin = 'native' AND pr.status = 'finalized' AND pl.origin = 'native' "
    "AND pl.province_of_employment = 'QC' "
    "AND pr.pay_date >= ? AND pr.pay_date <= ? " + _RQ_LINE_ORDER
)
_LINE_QUERY_INCLUDE_IMPORTED = (
    _RQ_LINE_SELECT + "WHERE pr.status = 'finalized' "
    "AND pl.province_of_employment = 'QC' "
    "AND pr.pay_date >= ? AND pr.pay_date <= ? " + _RQ_LINE_ORDER
)


def _fss_amount(fss_rate: Decimal | None, base: Decimal) -> Decimal:
    """Return the FSS contribution for a payroll ``base`` given ``fss_rate``.

    ``fss_rate`` is a percent (e.g. ``Decimal("1.65")``); FSS = ``fss_rate / 100``
    times ``base``, quantised to the cent (ROUND_HALF_UP). An unset rate yields 0
    (the app never derives the sliding FSS rate).
    """
    if fss_rate is None:
        return Decimal("0")
    return (fss_rate / _HUNDRED * base).quantize(_CENT, rounding=ROUND_HALF_UP)


def compute_rq_remittances(
    tax_year: int,
    frequency: RqRemitterFrequency,
    *,
    include_imported: bool = False,
    db_path: Path | str | None = None,
) -> list[RqRemittanceSummary]:
    """Aggregate RQ remittances by period over ``tax_year``'s finalized QC lines.

    Groups every finalized native **Quebec** pay line paid in ``tax_year`` into its
    RQ remittance period (by pay date) and sums the components in
    :class:`~decimal.Decimal`. FSS is computed per period from the operator's
    ``fss_rate`` app setting applied to that period's FSS-subject QC payroll
    (Σ gross + bonus); when the rate is unset FSS is 0. Only periods with at least
    one contributing QC line are returned, ordered by period start. The ``status``
    on each summary is the default ``"pending"``; use :func:`refresh_rq_remittances`
    to merge the persisted status.

    Args:
        tax_year: The calendar year to aggregate.
        frequency: The RQ remitter frequency setting the period boundaries.
        include_imported: When ``False`` (the default) only finalized
            **native** QC lines contribute. When ``True`` (an explicit opt-in)
            finalized **imported** QC lines are summed too via their transcribed
            figures; imported lines carry no employer QPIP (never
            recomputed), so none is added for them.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The per-period :class:`RqRemittanceSummary` list (imported lines excluded
        unless ``include_imported`` is set).

    Raises:
        UnsupportedRqRemitterFrequencyError: If ``frequency`` is not supported.
    """
    if frequency not in _SUPPORTED_FREQUENCIES:
        raise UnsupportedRqRemitterFrequencyError(
            f"Unsupported RQ remitter frequency {frequency!r}"
        )

    fss_rate = load_app_settings(db_path=db_path).fss_rate

    query = _LINE_QUERY_INCLUDE_IMPORTED if include_imported else _LINE_QUERY
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            query,
            (f"{tax_year}-01-01", f"{tax_year}-12-31"),
        )

    accumulators: dict[str, _PeriodAccumulator] = {}
    periods: dict[str, RqRemittancePeriod] = {}
    for row in rows:
        pay_date = date.fromisoformat(str(row["pay_date"]))
        period = period_for_pay_date(pay_date, frequency)
        acc = accumulators.get(period.label)
        if acc is None:
            acc = _PeriodAccumulator()
            accumulators[period.label] = acc
            periods[period.label] = period
        qpp = parse_decimal(row["cpp"])
        qpp2 = parse_decimal(row["cpp2"])
        acc.quebec_income_tax += parse_decimal(row["provincial_tax"])
        acc.qpp_employee += qpp
        acc.qpp_employer += qpp  # employer QPP = employee QPP (matched)
        acc.qpp2_employee += qpp2
        acc.qpp2_employer += qpp2  # employer QPP2 = employee QPP2 (matched)
        acc.qpip_employee += parse_decimal(row["qpip"])
        acc.qpip_employer += parse_decimal(row["employer_qpip"])
        acc.fss_base += parse_decimal(row["gross"]) + parse_decimal(row["bonus"])
        acc.run_ids.add(int(row["run_id"]))
        acc.line_count += 1

    summaries: list[RqRemittanceSummary] = []
    for label, acc in accumulators.items():
        fss = _fss_amount(fss_rate, acc.fss_base)
        total = (
            acc.quebec_income_tax
            + acc.qpp_employee
            + acc.qpp_employer
            + acc.qpp2_employee
            + acc.qpp2_employer
            + acc.qpip_employee
            + acc.qpip_employer
            + fss
        )
        summaries.append(
            RqRemittanceSummary(
                period=periods[label],
                quebec_income_tax=acc.quebec_income_tax,
                qpp_employee=acc.qpp_employee,
                qpp_employer=acc.qpp_employer,
                qpp2_employee=acc.qpp2_employee,
                qpp2_employer=acc.qpp2_employer,
                qpip_employee=acc.qpip_employee,
                qpip_employer=acc.qpip_employer,
                fss=fss,
                total_remittance=total,
                run_count=len(acc.run_ids),
                line_count=acc.line_count,
            )
        )
    summaries.sort(key=lambda s: s.period.period_start)
    return summaries


# ── Persistence + status tracking ───────────────────────────────────────────

# The ``rq_remittance`` money columns written by the upsert, in a fixed order.
_RQ_MONEY_FIELDS: tuple[str, ...] = (
    "quebec_income_tax",
    "qpp_employee",
    "qpp_employer",
    "qpp2_employee",
    "qpp2_employer",
    "qpip_employee",
    "qpip_employer",
    "fss",
    "total_remittance",
)

_RQ_REMITTANCE_COLUMNS = (
    "id, tax_year, period_label, due_date, " + ", ".join(_RQ_MONEY_FIELDS) + ", status"
)


def _upsert_summary(conn: sqlite3.Connection, summary: RqRemittanceSummary) -> None:
    """Upsert one period's figures, preserving the operator's status mark.

    A new period inserts with the default ``pending`` status; an existing period
    updates only its money/due-date columns via ``ON CONFLICT`` so a prior
    ``remitted`` mark survives a recomputation. Requires the
    ``idx_rq_remittance_period`` unique index.
    """
    upsert_period_row(
        conn,
        table="rq_remittance",
        money_fields=_RQ_MONEY_FIELDS,
        tax_year=summary.period.tax_year,
        period_label=summary.period.label,
        due_date=summary.period.due_date,
        money_values=[str(getattr(summary, field)) for field in _RQ_MONEY_FIELDS],
    )


def list_rq_remittances(tax_year: int, *, db_path: Path | str | None = None) -> list[RqRemittance]:
    """Return the persisted RQ remittance rows for ``tax_year``, ordered by due date.

    Args:
        tax_year: The calendar year.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The stored :class:`~payette.models.rq_remittance.RqRemittance` rows.
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_RQ_REMITTANCE_COLUMNS} FROM rq_remittance WHERE tax_year = ? "
            "ORDER BY due_date ASC, period_label ASC",
            (tax_year,),
        )
    return [RqRemittance.from_row(row) for row in rows]


def refresh_rq_remittances(
    tax_year: int,
    frequency: RqRemitterFrequency,
    *,
    include_imported: bool = False,
    db_path: Path | str | None = None,
) -> list[RqRemittanceSummary]:
    """Recompute ``tax_year``'s RQ remittances, persist them, and merge status.

    Computes the per-period summaries (:func:`compute_rq_remittances`), upserts each
    into the ``rq_remittance`` table preserving any existing pending/remitted mark,
    then returns the summaries with their persisted status attached. This is the
    method the RQ remittance view calls on open and after a year/frequency change.

    Args:
        tax_year: The calendar year to refresh.
        frequency: The RQ remitter frequency.
        include_imported: Forwarded to :func:`compute_rq_remittances` — an explicit
            opt-in to include finalized imported QC entries (default ``False`` keeps
            the native-only behaviour).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The per-period :class:`RqRemittanceSummary` list, status-merged, ordered by
        period start.
    """
    summaries = compute_rq_remittances(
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
            table="rq_remittance",
            tax_year=tax_year,
            kept_labels=[summary.period.label for summary in summaries],
        )

    statuses = {
        row.period_label: row.status for row in list_rq_remittances(tax_year, db_path=db_path)
    }
    merged = [
        summary.model_copy(update={"status": statuses.get(summary.period.label, "pending")})
        for summary in summaries
    ]
    _logger.info(
        "rq_remittances_refreshed",
        tax_year=tax_year,
        frequency=frequency,
        period_count=len(merged),
    )
    return merged


def set_rq_remittance_status(
    tax_year: int,
    period_label: str,
    status: str,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Set the pending/remitted status of one persisted RQ remittance period.

    Args:
        tax_year: The period's tax year.
        period_label: The period's label (e.g. ``"2026-03"``).
        status: One of
            :data:`~payette.models.rq_remittance.RQ_REMITTANCE_STATUSES`.
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ValueError: If ``status`` is not a tracked status.
        RqRemittanceServiceError: If no such period is stored (refresh it first).
    """
    if status not in RQ_REMITTANCE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RQ_REMITTANCE_STATUSES)}")

    with connect(db_path) as conn, transaction(conn):
        cursor = execute(
            conn,
            "UPDATE rq_remittance SET status = ? WHERE tax_year = ? AND period_label = ?",
            (status, tax_year, period_label),
        )
        if cursor.rowcount == 0:
            raise RqRemittanceServiceError(
                f"No RQ remittance period {period_label!r} in {tax_year}; refresh first"
            )

    _logger.info(
        "rq_remittance_status_set",
        tax_year=tax_year,
        period_label=period_label,
        status=status,
    )
