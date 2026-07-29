"""Tests for the read-only dashboard aggregation service.

Exercises :mod:`payette.services.dashboard` against the isolated migrated test
database: the pure T4 filing-deadline helper, the empty/fresh-vault state, YTD
totals, remittance overdue/upcoming detection (and that marking a period remitted
clears it), and CRA-edition freshness. All read-only; no Qt needed.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from payette.db import connect, execute
from payette.engine.editions import register_edition
from payette.holidays import is_business_day
from payette.models import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import (
    ALERT_ERROR,
    MONTHLY,
    build_dashboard,
    create_employee,
    refresh_remittances,
    save_employer,
    set_remittance_status,
    t4_filing_deadline,
)
from payette.services.payruns import insert_pay_line

_TODAY = date(2026, 7, 22)


def _seed_employee(db_path: Path) -> int:
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jane",
            last_name="Doe",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("1000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
        ),
        db_path=db_path,
    )
    assert employee.id is not None
    return employee.id


def _add_finalized_native_run(db_path: Path, employee_id: int, *, pay_date: date) -> None:
    """Insert a finalized native run with one representative line."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    12,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            assert run_id is not None
            insert_pay_line(
                conn,
                PayLine(
                    pay_run_id=run_id,
                    employee_id=employee_id,
                    origin="native",
                    gross=Decimal("1000.00"),
                    federal_tax=Decimal("100.00"),
                    provincial_tax=Decimal("50.00"),
                    cpp=Decimal("55.00"),
                    cpp2=Decimal("0.00"),
                    ei=Decimal("16.00"),
                    net=Decimal("779.00"),
                    employer_cpp=Decimal("55.00"),
                    employer_cpp2=Decimal("0.00"),
                    employer_ei=Decimal("22.40"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment="ON",
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# --------------------------------------------------------------------------- #
# T4 filing-deadline helper
# --------------------------------------------------------------------------- #
def test_t4_filing_deadline_rolls_off_weekend() -> None:
    # 2025 T4s are due the last day of Feb 2026 = Sat 2026-02-28 → Mon 2026-03-02.
    deadline = t4_filing_deadline(2025)
    assert deadline == date(2026, 3, 2)
    assert is_business_day(deadline)


def test_t4_filing_deadline_following_year_and_business_day() -> None:
    for tax_year in range(2020, 2031):
        deadline = t4_filing_deadline(tax_year)
        assert deadline.year == tax_year + 1
        assert deadline.month in (2, 3)  # last day of Feb, possibly rolled into March
        assert is_business_day(deadline)


# --------------------------------------------------------------------------- #
# Empty / fresh vault
# --------------------------------------------------------------------------- #
def test_empty_vault_degrades_gracefully(initialized_db: Path) -> None:
    data = build_dashboard(today=_TODAY, db_path=initialized_db)

    assert data.upcoming_runs == []
    assert data.next_remittance is None
    assert data.overdue_remittances == []
    assert data.remitter_configured is False
    assert data.ytd.has_activity is False
    assert data.ytd.gross == Decimal("0.00")
    assert data.ytd.employer_cost == Decimal("0.00")
    assert data.cra.has_data is False
    assert data.cra.in_effect is False
    # No CRA data is a hard blocker → an error-level alert is raised.
    assert any(a.level == ALERT_ERROR and "CRA" in a.text for a in data.alerts)


# --------------------------------------------------------------------------- #
# YTD totals
# --------------------------------------------------------------------------- #
def test_ytd_totals_sum_native_lines(initialized_db: Path) -> None:
    employee_id = _seed_employee(initialized_db)
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 13))

    data = build_dashboard(today=_TODAY, db_path=initialized_db)

    assert data.ytd.has_activity is True
    assert data.ytd.gross == Decimal("1000.00")
    # tax + cpp + cpp2 + ei (+ rpp/union/other = 0): 100 + 50 + 55 + 0 + 16.
    assert data.ytd.deductions == Decimal("221.00")
    assert data.ytd.net == Decimal("779.00")
    # earnings 1000 + employer cpp 55 + cpp2 0 + ei 22.40.
    assert data.ytd.employer_cost == Decimal("1077.40")


# --------------------------------------------------------------------------- #
# Remittance reminders
# --------------------------------------------------------------------------- #
def test_remittance_overdue_and_next(initialized_db: Path) -> None:
    save_employer(Employer(legal_name="Acme Co", remitter_type="monthly"), db_path=initialized_db)
    employee_id = _seed_employee(initialized_db)
    # January period → due mid-February 2026 → overdue as of July.
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    # July period → due mid-August 2026 → still upcoming.
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 7, 15))

    data = build_dashboard(today=_TODAY, db_path=initialized_db)

    assert data.remitter_configured is True
    assert [r.period_label for r in data.overdue_remittances] == ["2026-01"]
    assert data.overdue_remittances[0].overdue is True
    assert data.next_remittance is not None
    assert data.next_remittance.period_label == "2026-07"
    assert data.next_remittance.overdue is False
    assert any(a.level == ALERT_ERROR and "overdue" in a.text for a in data.alerts)


def test_marking_remitted_clears_overdue(initialized_db: Path) -> None:
    save_employer(Employer(legal_name="Acme Co", remitter_type="monthly"), db_path=initialized_db)
    employee_id = _seed_employee(initialized_db)
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))

    # Persist the computed periods, then mark the overdue one remitted.
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)
    set_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)

    data = build_dashboard(today=_TODAY, db_path=initialized_db)
    assert data.overdue_remittances == []
    assert data.next_remittance is None


def test_no_remitter_frequency_flags_configuration(initialized_db: Path) -> None:
    # Employer with no remitter type, but there is finalized activity to remit.
    save_employer(Employer(legal_name="Acme Co"), db_path=initialized_db)
    employee_id = _seed_employee(initialized_db)
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 13))

    data = build_dashboard(today=_TODAY, db_path=initialized_db)
    assert data.remitter_configured is False
    assert data.next_remittance is None
    assert any("remitter frequency" in a.text for a in data.alerts)


# --------------------------------------------------------------------------- #
# CRA edition freshness
# --------------------------------------------------------------------------- #
def test_cra_freshness_reports_active_edition(initialized_db: Path) -> None:
    register_edition(
        "2026-01",
        date(2026, 1, 1),
        downloaded_at=datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
        db_path=initialized_db,
    )

    data = build_dashboard(today=_TODAY, db_path=initialized_db)
    assert data.cra.has_data is True
    assert data.cra.in_effect is True
    assert data.cra.active_label == "2026-01"
    assert data.cra.latest_label == "2026-01"
    # An in-effect edition means no CRA error alert.
    assert not any("CRA" in a.text for a in data.alerts)
