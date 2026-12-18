# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Read-only home-dashboard aggregation.

Composes already-stored figures from the existing services into the small set of
tiles and alerts the on-unlock Dashboard panel (:mod:`payette.ui.panels.dashboard_panel`)
renders. Everything here is **read-only, synchronous, and offline**: no writes, no
network, no worker threads, and — crucially — **no recomputation of any
tax-numeric value**. Each number traces to a stored row: pay-schedule rules,
finalized/imported pay lines, persisted remittance status, and the CRA edition
manifest. It only *reads and sums* those figures.

The one thing computed here is a pure **calendar** value — the T4 filing deadline
(:func:`t4_filing_deadline`) — because no such helper exists anywhere else; it is
date arithmetic, not money or tax logic.

Money stays :class:`~decimal.Decimal`. No PII (SIN/DOB/banking) is read
or exposed — only aggregate money totals, dates, and edition labels.

The aggregation is deliberately tolerant of a sparse/fresh vault: every tile has a
defined empty state (``None`` / zero / ``False``) rather than raising, so the
dashboard renders cleanly on a brand-new database with no runs, no employer, and
no CRA data.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from payette.engine.editions import NoEditionError, list_editions, resolve
from payette.holidays import next_business_day
from payette.logging import get_logger
from payette.services.employer_service import get_employer
from payette.services.remittances import (
    RemitterFrequency,
    UnsupportedRemitterFrequencyError,
    compute_remittances,
    list_remittances,
    resolve_frequency,
)
from payette.services.reporting import PayrollSummaryRow, cost_of_labour, payroll_summary
from payette.services.schedule_service import list_schedules, suggest_for_run
from payette.services.tax_config_service import edition_signature_status_for_label

_logger = get_logger("payette.services.dashboard")

_ZERO = Decimal("0.00")

# How many days ahead a remittance/year-end due date is flagged as an upcoming
# reminder (a hint-level alert). Overdue items alert regardless of this window.
REMITTANCE_SOON_DAYS = 14
YEAR_END_SOON_DAYS = 60

# Alert severities. They map onto the two app-specific theme tokens the dashboard
# view can color (``error`` / ``hint`` — see :mod:`payette.ui.theme`); there is no
# third routed token, so "attention needed now" is ``error`` and "heads-up" is
# ``hint``.
ALERT_ERROR = "error"
ALERT_HINT = "hint"
_ALERT_RANK = {ALERT_ERROR: 0, ALERT_HINT: 1}


# --------------------------------------------------------------------------- #
# View models (plain frozen dataclasses — view state, never persisted)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Alert:
    """One dashboard alert-strip entry.

    Attributes:
        level: :data:`ALERT_ERROR` (needs attention now) or :data:`ALERT_HINT`
            (a heads-up), used by the view to pick the theme color.
        text: The operator-facing message. Never contains PII.
    """

    level: str
    text: str


@dataclass(frozen=True)
class UpcomingRun:
    """The next scheduled pay run for one configured pay frequency.

    Attributes:
        pay_period: The frequency (52/26/24/12).
        pay_date: The next scheduled pay date (from the configured pay-schedule rule).
        period_start: Inclusive first day of the pay period.
        period_end: Inclusive last day of the pay period.
        overdue: Whether ``pay_date`` is in the past (scheduled but not yet run).
    """

    pay_period: int
    pay_date: date
    period_start: date
    period_end: date
    overdue: bool


@dataclass(frozen=True)
class RemittanceReminder:
    """A single pending remittance period the operator still owes the CRA.

    Attributes:
        tax_year: The calendar year the period falls in.
        period_label: The period identifier (e.g. ``"2026-03"``).
        due_date: The CRA remittance due date (already business-day-rolled).
        amount: The total remittance owed for the period (``Decimal``).
        days_until: Whole days from "today" to ``due_date`` (negative if overdue).
        overdue: Whether the period is pending and past due.
    """

    tax_year: int
    period_label: str
    due_date: date
    amount: Decimal
    days_until: int
    overdue: bool


@dataclass(frozen=True)
class DashboardYtd:
    """Company-wide year-to-date money tiles for the current year.

    Sums finalized native **and** imported pay lines (imported history feeds YTD);
    employer cost is native-only because employer-side figures are populated only
    on native lines (imported history was costed elsewhere).

    Attributes:
        tax_year: The year these totals cover.
        gross: Gross + bonus earnings.
        deductions: Total employee deductions (tax + CPP/CPP2/EI + RPP + union +
            other).
        net: Net pay.
        employer_cost: Total employer cost (earnings + employer CPP/CPP2/EI),
            native runs only.
        has_activity: Whether any run contributed (drives the empty state).
    """

    tax_year: int
    gross: Decimal
    deductions: Decimal
    net: Decimal
    employer_cost: Decimal
    has_activity: bool


@dataclass(frozen=True)
class YearEndReminder:
    """The next upcoming T4 filing deadline.

    Attributes:
        tax_year: The tax year whose T4s are due.
        deadline: The filing deadline (last day of February following the tax
            year, rolled to the next business day).
        days_until: Whole days from "today" to ``deadline`` (negative if passed).
        has_activity: Whether that tax year has any pay activity to file.
    """

    tax_year: int
    deadline: date
    days_until: int
    has_activity: bool


@dataclass(frozen=True)
class CraDataStatus:
    """CRA rate-data freshness for the dashboard.

    Attributes:
        installed_count: Number of CRA editions recorded in the vault.
        active_label: The edition in effect for "today" (``None`` if none is —
            editions exist but none has an effective date on or before today, or
            none are installed at all).
        active_effective_start: Effective date of the active edition, or ``None``.
        active_downloaded_at: Download timestamp of the active edition, or ``None``.
        latest_label: The newest installed edition by effective date, or ``None``.
        active_signature_status: ``"verified"`` when the active edition's config
            carries a valid project Ed25519 signature (a repo fetch or a signed
            disk import), ``"unverified"`` for a locally-built or unsigned config,
            or ``None`` when no edition is in effect.
        pending_label: The earliest installed edition not yet in effect, or ``None``.
        pending_effective_start: Effective date of the pending edition, or ``None``.
    """

    installed_count: int
    active_label: str | None
    active_effective_start: date | None
    active_downloaded_at: datetime | None
    latest_label: str | None
    active_signature_status: str | None = None
    pending_label: str | None = None
    pending_effective_start: date | None = None

    @property
    def has_data(self) -> bool:
        """Whether any CRA edition is installed."""
        return self.installed_count > 0

    @property
    def in_effect(self) -> bool:
        """Whether an edition is in effect for today (payroll can be run today)."""
        return self.active_label is not None


@dataclass(frozen=True)
class DashboardData:
    """Everything the on-unlock landing view renders, computed read-only.

    Attributes:
        as_of: The reference "today" the snapshot was computed for.
        tax_year: The current tax year (``as_of.year``).
        upcoming_runs: Next scheduled run per configured frequency (may be empty).
        next_remittance: The soonest pending remittance due on/after ``as_of``, or
            ``None``.
        overdue_remittances: Pending remittance periods already past due.
        remitter_configured: Whether a remitter frequency could be resolved from
            the employer profile (``False`` ⇒ remittance tiles are unavailable).
        ytd: Company year-to-date money totals.
        year_end: The next upcoming T4 filing deadline.
        cra: CRA rate-data freshness.
        alerts: The alert-strip entries, most severe first.
    """

    as_of: date
    tax_year: int
    upcoming_runs: list[UpcomingRun]
    next_remittance: RemittanceReminder | None
    overdue_remittances: list[RemittanceReminder]
    remitter_configured: bool
    ytd: DashboardYtd
    year_end: YearEndReminder
    cra: CraDataStatus
    alerts: list[Alert] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Pure calendar helper — the one thing not read straight from a row
# --------------------------------------------------------------------------- #
def t4_filing_deadline(tax_year: int) -> date:
    """Return the CRA T4 filing deadline for ``tax_year``.

    T4 information returns are due on or before the **last day of February**
    following the tax year; when that day is a Saturday, Sunday, or public
    holiday the deadline rolls to the next business day (CRA RC4120). This is pure
    calendar arithmetic — no rate data, no money.

    Args:
        tax_year: The calendar year the T4s report.

    Returns:
        The filing deadline date.
    """
    following = tax_year + 1
    last_of_feb = date(following, 2, calendar.monthrange(following, 2)[1])
    return next_business_day(last_of_feb)


# --------------------------------------------------------------------------- #
# Per-tile builders
# --------------------------------------------------------------------------- #
def _upcoming_runs(today: date, db_path: Path | str | None) -> list[UpcomingRun]:
    """Next scheduled run for each configured, active pay-schedule frequency."""
    runs: list[UpcomingRun] = []
    for schedule in list_schedules(db_path=db_path):
        if not schedule.active:
            continue
        dates = suggest_for_run(schedule.pay_period, today=today, db_path=db_path)
        if dates is None:
            continue
        runs.append(
            UpcomingRun(
                pay_period=schedule.pay_period,
                pay_date=dates.pay_date,
                period_start=dates.period_start,
                period_end=dates.period_end,
                overdue=dates.pay_date < today,
            )
        )
    runs.sort(key=lambda r: r.pay_date)
    return runs


def _pending_reminders(
    today: date,
    frequency: RemitterFrequency,
    db_path: Path | str | None,
) -> list[RemittanceReminder]:
    """Every still-pending remittance period across this and the prior year.

    The prior year is included so a December period whose due date lands in the
    following January/February still surfaces early in the new year. Due dates and
    amounts come from the read-only :func:`compute_remittances`; the pending/
    remitted flag comes from the persisted rows (:func:`list_remittances`) — the
    two are merged here without ever calling the writing ``refresh_remittances``.
    """
    reminders: list[RemittanceReminder] = []
    for year in (today.year - 1, today.year):
        summaries = compute_remittances(year, frequency, db_path=db_path)
        if not summaries:
            continue
        statuses = {row.period_label: row.status for row in list_remittances(year, db_path=db_path)}
        for summary in summaries:
            status = statuses.get(summary.period.label, "pending")
            if status != "pending":
                continue
            due = summary.period.due_date
            reminders.append(
                RemittanceReminder(
                    tax_year=year,
                    period_label=summary.period.label,
                    due_date=due,
                    amount=summary.total_remittance,
                    days_until=(due - today).days,
                    overdue=due < today,
                )
            )
    reminders.sort(key=lambda r: r.due_date)
    return reminders


def _deductions(row: PayrollSummaryRow) -> Decimal:
    """Total employee deductions for a payroll-summary row (Decimal, no float)."""
    return (
        row.federal_tax
        + row.provincial_tax
        + row.cpp
        + row.cpp2
        + row.ei
        + row.rpp
        + row.union_dues
        + row.other_deductions
    )


def _ytd_totals(tax_year: int, db_path: Path | str | None) -> DashboardYtd:
    """Company YTD gross/deductions/net (native + imported) and employer cost."""
    summary = payroll_summary(tax_year=tax_year, finalized_only=True, db_path=db_path)
    native, imported = summary.native_total, summary.imported_total
    gross = native.gross + native.bonus + imported.gross + imported.bonus
    deductions = _deductions(native) + _deductions(imported)
    net = native.net + imported.net
    employer_cost = cost_of_labour(
        tax_year=tax_year, finalized_only=True, db_path=db_path
    ).total.total_cost
    has_activity = bool(summary.native_rows or summary.imported_rows)
    return DashboardYtd(
        tax_year=tax_year,
        gross=gross,
        deductions=deductions,
        net=net,
        employer_cost=employer_cost,
        has_activity=has_activity,
    )


def _year_has_activity(tax_year: int, db_path: Path | str | None) -> bool:
    """Whether ``tax_year`` has any finalized native or imported pay activity."""
    summary = payroll_summary(tax_year=tax_year, finalized_only=True, db_path=db_path)
    return bool(summary.native_rows or summary.imported_rows)


def _year_end_reminder(today: date, db_path: Path | str | None) -> YearEndReminder:
    """The next upcoming T4 filing deadline and whether that year has activity.

    Before that year's deadline passes, the relevant year is the one just ended
    (its slips are due end of February); once the deadline is past, the next
    deadline is for the current year, due the following February.
    """
    prior_year = today.year - 1
    deadline = t4_filing_deadline(prior_year)
    tax_year = prior_year
    if today > deadline:
        tax_year = today.year
        deadline = t4_filing_deadline(tax_year)
    return YearEndReminder(
        tax_year=tax_year,
        deadline=deadline,
        days_until=(deadline - today).days,
        has_activity=_year_has_activity(tax_year, db_path=db_path),
    )


def _cra_status(today: date, db_path: Path | str | None) -> CraDataStatus:
    """CRA edition freshness: installed editions and the one in effect today."""
    editions = list_editions(db_path=db_path)
    latest_label = editions[-1].label if editions else None
    upcoming = [e for e in editions if e.effective_start > today]
    pending = min(upcoming, key=lambda e: e.effective_start) if upcoming else None
    try:
        active = resolve(today, db_path=db_path)
    except NoEditionError:
        return CraDataStatus(
            installed_count=len(editions),
            active_label=None,
            active_effective_start=None,
            active_downloaded_at=None,
            latest_label=latest_label,
            pending_label=pending.label if pending else None,
            pending_effective_start=pending.effective_start if pending else None,
        )
    return CraDataStatus(
        installed_count=len(editions),
        active_label=active.label,
        active_effective_start=active.effective_start,
        active_downloaded_at=active.downloaded_at,
        latest_label=latest_label,
        active_signature_status=edition_signature_status_for_label(active.label),
        pending_label=pending.label if pending else None,
        pending_effective_start=pending.effective_start if pending else None,
    )


# --------------------------------------------------------------------------- #
# Alert synthesis
# --------------------------------------------------------------------------- #
def _build_alerts(
    *,
    overdue_remittances: list[RemittanceReminder],
    next_remittance: RemittanceReminder | None,
    remitter_configured: bool,
    ytd: DashboardYtd,
    year_end: YearEndReminder,
    cra: CraDataStatus,
) -> list[Alert]:
    """Synthesize the alert-strip entries from the computed tiles, most severe first."""
    alerts: list[Alert] = []

    # CRA data — a hard blocker for running payroll, so error-level.
    if not cra.has_data:
        alerts.append(
            Alert(
                ALERT_ERROR,
                "No CRA tax data has been downloaded. Download an edition "
                "(Tools → Download CRA Edition) before running payroll.",
            )
        )
    elif not cra.in_effect:
        alerts.append(
            Alert(
                ALERT_ERROR,
                "No CRA edition is in effect for today's date. Download the current "
                "edition (Tools → Download CRA Edition).",
            )
        )

    # Overdue remittances — aggregated into one error rather than one per period.
    if overdue_remittances:
        oldest = overdue_remittances[0]
        count = len(overdue_remittances)
        noun = "remittance period is" if count == 1 else "remittance periods are"
        alerts.append(
            Alert(
                ALERT_ERROR,
                f"{count} source-deduction {noun} overdue "
                f"(oldest was due {oldest.due_date.isoformat()}).",
            )
        )

    # Upcoming remittance within the reminder window — a heads-up.
    if next_remittance is not None and 0 <= next_remittance.days_until <= REMITTANCE_SOON_DAYS:
        alerts.append(
            Alert(
                ALERT_HINT,
                f"Source-deduction remittance for {next_remittance.period_label} is due "
                f"{next_remittance.due_date.isoformat()} "
                f"({next_remittance.days_until} day(s)).",
            )
        )

    # A configuration nudge when there is money to remit but no frequency is set.
    if not remitter_configured and ytd.has_activity:
        alerts.append(
            Alert(
                ALERT_HINT,
                "Set a remitter frequency on the employer profile to track "
                "source-deduction remittance due dates.",
            )
        )

    # Year-end filing deadline approaching, but only when that year has slips to file.
    if year_end.has_activity and 0 <= year_end.days_until <= YEAR_END_SOON_DAYS:
        alerts.append(
            Alert(
                ALERT_HINT,
                f"T4 filing for {year_end.tax_year} is due {year_end.deadline.isoformat()} "
                f"({year_end.days_until} day(s)).",
            )
        )

    alerts.sort(key=lambda a: _ALERT_RANK.get(a.level, 99))
    return alerts


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def build_dashboard(
    *,
    today: date | None = None,
    db_path: Path | str | None = None,
) -> DashboardData:
    """Assemble the read-only dashboard snapshot for the landing view.

    Reads pay-schedule rules, finalized/imported pay lines, persisted remittance
    status, and the CRA edition manifest, and returns the computed tiles + alerts.
    Never writes, never touches the network, and recomputes nothing tax-numeric —
    it only reads and sums stored figures. Tolerant of a fresh vault:
    every tile has a defined empty state.

    Args:
        today: The reference date (defaults to :meth:`date.today`); injectable for
            deterministic tests.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`DashboardData` snapshot.
    """
    as_of = today if today is not None else date.today()
    tax_year = as_of.year

    upcoming_runs = _upcoming_runs(as_of, db_path)

    remitter_configured = True
    overdue_remittances: list[RemittanceReminder] = []
    next_remittance: RemittanceReminder | None = None
    employer = get_employer(db_path=db_path)
    try:
        frequency = resolve_frequency(employer.remitter_type if employer else None)
    except UnsupportedRemitterFrequencyError:
        remitter_configured = False
    else:
        reminders = _pending_reminders(as_of, frequency, db_path)
        overdue_remittances = [r for r in reminders if r.overdue]
        upcoming = [r for r in reminders if not r.overdue]
        next_remittance = upcoming[0] if upcoming else None

    ytd = _ytd_totals(tax_year, db_path)
    year_end = _year_end_reminder(as_of, db_path)
    cra = _cra_status(as_of, db_path)

    alerts = _build_alerts(
        overdue_remittances=overdue_remittances,
        next_remittance=next_remittance,
        remitter_configured=remitter_configured,
        ytd=ytd,
        year_end=year_end,
        cra=cra,
    )

    _logger.info(
        "dashboard_built",
        tax_year=tax_year,
        upcoming_runs=len(upcoming_runs),
        overdue_remittances=len(overdue_remittances),
        alerts=len(alerts),
        cra_in_effect=cra.in_effect,
    )
    return DashboardData(
        as_of=as_of,
        tax_year=tax_year,
        upcoming_runs=upcoming_runs,
        next_remittance=next_remittance,
        overdue_remittances=overdue_remittances,
        remitter_configured=remitter_configured,
        ytd=ytd,
        year_end=year_end,
        cra=cra,
        alerts=alerts,
    )
