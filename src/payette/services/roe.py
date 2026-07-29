# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Record of Employment (ROE) computation, assembly, and storage.

Builds a Service Canada **Record of Employment** for a terminated employee from
pay-run history. The ROE blocks are computed from the same finalized ``pay_line``
rows the T4 path uses (native *and* imported), joined to their ``pay_run`` for the
pay-period dates, plus the employee identity and the employer (issuer) identity:

* **Block 6** — pay-period type, from the employee's most recent run frequency.
* **Block 10** — first day worked (employee hire date, else earliest period start).
* **Block 11** — last day for which paid (termination date, else latest period end).
* **Block 12** — final pay period ending date (latest period end).
* **Block 15A** — total insurable hours over the reported pay periods.
* **Block 15B** — total insurable earnings over the reported pay periods.
* **Block 15C** — insurable earnings by pay period (period 1 = most recent).

The number of pay periods reported is Service-Canada-defined by pay-period type
(weekly 53, biweekly 27, semi-monthly 25, monthly 13; :data:`ROE_MAX_PAY_PERIODS`)
— never invented. Insurable earnings per period are ``gross + bonus``,
matching the pay-run/T4 convention that all remuneration is insurable (taxable
benefits and non-fully-insurable earnings are future work). Insurable hours
come from the perpetually-retained ``pay_line.insurable_hours``; a period
with no recorded hours (salaried lines, or lines predating hours retention)
contributes nothing and leaves block 15A incomplete, which the operator resolves
with an override (:attr:`RoeComputation.hours_complete`).

Money is summed in Python with :class:`~decimal.Decimal` (never SQL ``SUM`` on the
TEXT columns). The reason (block 16), dates, occupation, separation
payments (block 17), and comment (block 18) are operator inputs layered on top of
the computed core in :func:`assemble_roe`. The app only writes the ROE files the
operator uploads to ROE Web; it submits nothing.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from payette.db import connect, execute, fetch_all
from payette.formatting import decimal_from_text
from payette.logging import get_logger
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.roe import (
    ROE_MAX_PAY_PERIODS,
    ROE_PAY_PERIOD_TYPES,
    RoeData,
    RoePayPeriod,
)
from payette.output.roe import render_roe_sheet
from payette.output.roe_xml import render_roe_xml
from payette.services.employee_service import get_employee
from payette.services.employer_service import get_employer

_logger = get_logger("payette.services.roe")


class RoeServiceError(Exception):
    """Base class for ROE service errors."""


class EmployeeNotFoundError(RoeServiceError):
    """Raised when the ROE is requested for an employee id that does not exist."""


class NoRoeHistoryError(RoeServiceError):
    """Raised when the employee has no finalized pay lines to build a ROE from.

    A ROE's insurable hours/earnings and employment dates are derived from pay-run
    history; with no finalized runs there is nothing to compute (figures
    are never invented).
    """


class NoEmployerProfileError(RoeServiceError):
    """Raised when a ROE is requested before the employer (issuer) profile is saved.

    A ROE carries the employer's identity (block 4) and payroll account (block 5);
    there is nothing to issue it under until the profile exists.
    """


class UnsupportedPayPeriodError(RoeServiceError):
    """Raised when the employee's run frequency has no ROE pay-period-type mapping."""


# One row per finalized pay line for the employee, newest pay date first, joined to
# its run for the pay-period dates and frequency. Both origins count (native and
# imported), matching the T4/YTD rule. Draft runs are excluded.
_HISTORY_QUERY = (
    "SELECT pl.gross, pl.bonus, pl.insurable_hours, "
    "pr.pay_date, pr.period_start, pr.period_end, pr.pay_period "
    "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
    "WHERE pl.employee_id = ? AND pr.status = 'finalized' "
    "ORDER BY pr.pay_date DESC, pl.id DESC"
)


def _parse_date(value: object) -> date:
    """Parse an ISO date TEXT value into a :class:`datetime.date`."""
    return date.fromisoformat(str(value))


@dataclass(frozen=True)
class _HistoryRow:
    """One finalized pay line's ROE-relevant figures (parsed from the DB row)."""

    pay_date: date
    period_start: date
    period_end: date
    pay_period: int
    insurable_earnings: Decimal
    insurable_hours: Decimal | None


@dataclass(frozen=True)
class RoeComputation:
    """The ROE fields computed from pay-run history, before operator input.

    Attributes:
        pay_period_frequency: The CRA pay-period frequency (periods/year).
        pay_period_type: Block 6 pay-period type label.
        first_day_worked: Block 10 — hire date, else earliest period start.
        last_day_paid: Block 11 — termination date, else latest period end.
        final_pay_period_end: Block 12 — latest period end.
        total_insurable_hours: Block 15A — sum of recorded hours in the reported periods.
        hours_complete: ``True`` iff every reported period had recorded hours; when
            ``False`` block 15A is incomplete and needs an operator override.
        total_insurable_earnings: Block 15B — sum of insurable earnings.
        final_earnings: Insurable earnings of the most recent period (period 1).
        pay_periods: Block 15C — reported periods, period 1 (most recent) first.
    """

    pay_period_frequency: int
    pay_period_type: str
    first_day_worked: date
    last_day_paid: date
    final_pay_period_end: date
    total_insurable_hours: Decimal
    hours_complete: bool
    total_insurable_earnings: Decimal
    final_earnings: Decimal
    pay_periods: tuple[RoePayPeriod, ...]


def _read_history(conn: sqlite3.Connection, employee_id: int) -> list[_HistoryRow]:
    """Read the employee's finalized pay-line history, newest first."""
    rows = fetch_all(conn, _HISTORY_QUERY, (employee_id,))
    history: list[_HistoryRow] = []
    for row in rows:
        hours = row["insurable_hours"]
        history.append(
            _HistoryRow(
                pay_date=_parse_date(row["pay_date"]),
                period_start=_parse_date(row["period_start"]),
                period_end=_parse_date(row["period_end"]),
                pay_period=int(row["pay_period"]),
                insurable_earnings=decimal_from_text(row["gross"])
                + decimal_from_text(row["bonus"]),
                insurable_hours=None if hours is None else decimal_from_text(hours),
            )
        )
    return history


def _compute_from_history(history: list[_HistoryRow], employee: Employee) -> RoeComputation:
    """Compute the ROE core fields from an employee's finalized history.

    ``history`` must be non-empty and ordered newest pay date first.
    """
    frequency = history[0].pay_period
    pay_period_type = ROE_PAY_PERIOD_TYPES.get(frequency)
    if pay_period_type is None:  # pragma: no cover - frequency is CHECK-constrained
        raise UnsupportedPayPeriodError(
            f"Pay-period frequency {frequency} has no ROE pay-period type mapping"
        )

    window = ROE_MAX_PAY_PERIODS[frequency]
    reported = history[:window]

    pay_periods: list[RoePayPeriod] = []
    total_earnings = Decimal("0")
    total_hours = Decimal("0")
    hours_complete = True
    for index, row in enumerate(reported, start=1):
        pay_periods.append(
            RoePayPeriod(
                period_number=index,
                period_end=row.period_end,
                insurable_earnings=row.insurable_earnings,
                insurable_hours=row.insurable_hours,
            )
        )
        total_earnings += row.insurable_earnings
        if row.insurable_hours is None:
            hours_complete = False
        else:
            total_hours += row.insurable_hours

    earliest_period_start = min(row.period_start for row in history)
    latest_period_end = history[0].period_end

    first_day_worked = employee.hire_date or earliest_period_start
    last_day_paid = employee.termination_date or latest_period_end

    return RoeComputation(
        pay_period_frequency=frequency,
        pay_period_type=pay_period_type,
        first_day_worked=first_day_worked,
        last_day_paid=last_day_paid,
        final_pay_period_end=latest_period_end,
        total_insurable_hours=total_hours,
        hours_complete=hours_complete,
        total_insurable_earnings=total_earnings,
        final_earnings=reported[0].insurable_earnings,
        pay_periods=tuple(pay_periods),
    )


def compute_roe_history(employee_id: int, *, db_path: Path | str | None = None) -> RoeComputation:
    """Compute a terminated employee's ROE core fields from pay-run history.

    Args:
        employee_id: The employee to build the ROE for.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The computed :class:`RoeComputation` (dates, block-15 figures, periods).

    Raises:
        EmployeeNotFoundError: If the employee does not exist.
        NoRoeHistoryError: If the employee has no finalized pay lines.
        UnsupportedPayPeriodError: If the run frequency has no ROE type mapping.
    """
    employee = get_employee(employee_id, db_path=db_path)
    if employee is None:
        raise EmployeeNotFoundError(f"No employee with id {employee_id}")

    with connect(db_path) as conn:
        history = _read_history(conn, employee_id)

    if not history:
        raise NoRoeHistoryError(
            f"Employee {employee.employee_number} has no finalized pay lines; "
            "a ROE cannot be built without run history"
        )
    return _compute_from_history(history, employee)


def _join_address(
    *,
    line1: str | None,
    line2: str | None,
    city: str | None,
    province: str | None,
    postal_code: str | None,
    country: str | None,
) -> str | None:
    """Join address parts into a single presentational string, or ``None`` if empty.

    The country is included only when at least one street/region part is present,
    so a profile with only the defaulted country does not render as a bare "CA".
    """
    region = " ".join(part for part in (city, province, postal_code) if part)
    parts = [part for part in (line1, line2, region) if part]
    if not parts:
        return None
    if country:
        parts.append(country)
    return ", ".join(parts)


def _employer_address(employer: Employer) -> str | None:
    """Return the employer's address as a single presentational string."""
    return _join_address(
        line1=employer.address_line1,
        line2=employer.address_line2,
        city=employer.city,
        province=employer.province,
        postal_code=employer.postal_code,
        country=employer.country,
    )


def _employee_address(employee: Employee) -> str | None:
    """Return the employee's address as a single presentational string."""
    return _join_address(
        line1=employee.address_line1,
        line2=employee.address_line2,
        city=employee.city,
        province=employee.province,
        postal_code=employee.postal_code,
        country=employee.country,
    )


def _payroll_account(employer: Employer) -> str | None:
    """Return the employer's CRA payroll account (ROE block 5).

    Prefers the composed BN15 (business number + RP account) when both are present
    and combine cleanly; otherwise returns whichever identifier is available. No
    format is invented — stored values are presented for the operator to verify.
    """
    bn = employer.business_number
    rp = employer.rp_account
    if bn and rp:
        return rp if rp.startswith(bn) else f"{bn}{rp}"
    return rp or bn


def assemble_roe(
    employee_id: int,
    *,
    reason_code: str,
    first_day_worked: date | None = None,
    last_day_paid: date | None = None,
    final_pay_period_end: date | None = None,
    occupation: str | None = None,
    expected_recall_date: date | None = None,
    total_insurable_hours: Decimal | None = None,
    vacation_pay: Decimal | None = None,
    stat_holiday_pay: Decimal | None = None,
    other_monies: Decimal | None = None,
    comment: str | None = None,
    serial_number: str | None = None,
    language: str = "E",
    db_path: Path | str | None = None,
) -> RoeData:
    """Assemble a validated :class:`~payette.models.roe.RoeData` for an employee.

    Computes the core fields from history (:func:`compute_roe_history`), joins the
    employer (issuer) and employee identity, and layers the operator inputs on top.
    Any ``None`` date/hours override falls back to the computed value; the reason
    code (block 16) is required. The returned model validates every field at
    construction (SIN, amounts, the block-18-required-for-``K`` rule).

    Args:
        employee_id: The employee to issue the ROE for.
        reason_code: Block 16 reason letter (required).
        first_day_worked: Block 10 override; ``None`` uses the computed value.
        last_day_paid: Block 11 override; ``None`` uses the computed value.
        final_pay_period_end: Block 12 override; ``None`` uses the computed value.
        occupation: Block 13 occupation/title.
        expected_recall_date: Block 14 expected recall date.
        total_insurable_hours: Block 15A override; ``None`` uses the computed sum
            (needed when history has salaried/unrecorded hours).
        vacation_pay: Block 17A vacation pay.
        stat_holiday_pay: Block 17B statutory-holiday pay.
        other_monies: Block 17C other monies.
        comment: Block 18 comment (required when ``reason_code`` is ``K``).
        serial_number: Block 1 serial number (usually ``None`` for a new ROE).
        language: Block 20 communication preference (``E``/``F``).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled, validated :class:`~payette.models.roe.RoeData`.

    Raises:
        EmployeeNotFoundError / NoRoeHistoryError / NoEmployerProfileError: as applicable.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError("Save the employer profile before issuing a ROE")

    employee = get_employee(employee_id, db_path=db_path)
    if employee is None:
        raise EmployeeNotFoundError(f"No employee with id {employee_id}")

    computation = compute_roe_history(employee_id, db_path=db_path)

    return RoeData(
        employer_name=employer.operating_name or employer.legal_name,
        employer_address=_employer_address(employer),
        payroll_account=_payroll_account(employer),
        payroll_reference=employee.employee_number,
        employee_sin=employee.sin,
        employee_first_name=employee.first_name,
        employee_last_name=employee.last_name,
        employee_middle_name=employee.middle_name,
        employee_address=_employee_address(employee),
        pay_period_type=computation.pay_period_type,
        first_day_worked=first_day_worked or computation.first_day_worked,
        last_day_paid=last_day_paid or computation.last_day_paid,
        final_pay_period_end=final_pay_period_end or computation.final_pay_period_end,
        occupation=occupation,
        expected_recall_date=expected_recall_date,
        total_insurable_hours=(
            total_insurable_hours
            if total_insurable_hours is not None
            else computation.total_insurable_hours
        ),
        total_insurable_earnings=computation.total_insurable_earnings,
        pay_periods=computation.pay_periods,
        reason_code=reason_code,
        vacation_pay=vacation_pay,
        stat_holiday_pay=stat_holiday_pay,
        other_monies=other_monies,
        comment=comment,
        final_earnings=computation.final_earnings,
        serial_number=serial_number,
        language=language,
        issuer_name=employer.contact_name,
        issuer_phone=employer.contact_phone,
    )


def save_roe(roe: RoeData, employee_id: int, *, db_path: Path | str | None = None) -> int:
    """Persist an issued ROE and its block-15C periods for audit/reproducibility.

    Inserts one ``roe`` row and its ``roe_pay_period`` children inside a single
    transaction. Monetary/quantity values are stored as canonical decimal TEXT;
    dates as ISO TEXT. Returns the new ``roe`` row id.

    Args:
        roe: The assembled ROE to store.
        employee_id: The employee the ROE is for (the ``roe.employee_id`` FK).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The inserted ``roe`` row's primary key.
    """
    created_at = datetime.now(UTC).isoformat()
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO roe ("
                "employee_id, serial_number, first_day_worked, last_day_paid, "
                "final_pay_period_end, reason_code, pay_period_type, "
                "total_insurable_hours, total_insurable_earnings, final_earnings, "
                "occupation, comment, expected_recall_date, vacation_pay, "
                "stat_holiday_pay, other_monies, created_at, status"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'issued')",
                (
                    employee_id,
                    roe.serial_number,
                    roe.first_day_worked.isoformat(),
                    roe.last_day_paid.isoformat(),
                    roe.final_pay_period_end.isoformat(),
                    roe.reason_code,
                    roe.pay_period_type,
                    str(roe.total_insurable_hours),
                    str(roe.total_insurable_earnings),
                    str(roe.final_earnings),
                    roe.occupation,
                    roe.comment,
                    roe.expected_recall_date.isoformat() if roe.expected_recall_date else None,
                    str(roe.vacation_pay) if roe.vacation_pay is not None else None,
                    str(roe.stat_holiday_pay) if roe.stat_holiday_pay is not None else None,
                    str(roe.other_monies) if roe.other_monies is not None else None,
                    created_at,
                ),
            )
            roe_id = int(cursor.lastrowid) if cursor.lastrowid is not None else 0
            for period in roe.pay_periods:
                execute(
                    conn,
                    "INSERT INTO roe_pay_period ("
                    "roe_id, period_number, period_end, insurable_earnings, insurable_hours"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (
                        roe_id,
                        period.period_number,
                        period.period_end.isoformat() if period.period_end else None,
                        str(period.insurable_earnings),
                        str(period.insurable_hours) if period.insurable_hours is not None else None,
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("roe_saved", roe_id=roe_id, employee_id=employee_id)
    return roe_id


def generate_roe_sheet(roe: RoeData, out_path: Path | str) -> Path:
    """Render an assembled ROE to the human-readable data-entry sheet.

    Pure render (no database access) so it is safe to run on a worker thread.

    Args:
        roe: The assembled ROE.
        out_path: Destination PDF path.

    Returns:
        The written PDF path.
    """
    path = render_roe_sheet(roe, out_path)
    _logger.info("roe_sheet_generated", reason_code=roe.reason_code)
    return path


def generate_roe_xml(roe: RoeData, out_path: Path | str) -> Path:
    """Render an assembled ROE to the ROE Web bulk payroll-extract XML.

    Pure render (no database access) so it is safe to run on a worker thread.

    Args:
        roe: The assembled ROE.
        out_path: Destination XML path.

    Returns:
        The written XML path.
    """
    path = render_roe_xml(roe, out_path)
    _logger.info("roe_xml_generated", reason_code=roe.reason_code)
    return path
