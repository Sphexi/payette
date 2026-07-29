"""Tests for the Revenu Québec remittance service.

Covers the RQ remitter-frequency resolution and period/due-date arithmetic (with
the **Quebec** holiday calendar, including the Saint-Jean-Baptiste June 24 case),
the per-period aggregation over finalized native **Quebec** lines (QPP/QPP2/QPIP
employee + employer, Québec income tax, and the operator-configured FSS), the
exclusion of imported lines and the province filter, and the
persist-and-track (pending/remitted) status flow. Money is asserted exactly in
:class:`~decimal.Decimal`.

Finalized native QC runs are built by inserting ``pay_run``/``pay_line`` rows
directly (via the shared persistence helpers) so several pay dates can be set up
with precise, round figures.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute
from payette.holidays import add_working_days
from payette.models import AppSettings, Employee
from payette.models.payrun import PayLine
from payette.services import (
    create_employee,
    save_app_settings,
)
from payette.services.payruns import insert_pay_line
from payette.services.rq_remittances import (
    ANNUAL,
    MONTHLY,
    QUARTERLY,
    TWICE_MONTHLY,
    WEEKLY,
    UnsupportedRqRemitterFrequencyError,
    compute_rq_remittances,
    list_rq_remittances,
    period_for_pay_date,
    periods_for_year,
    refresh_rq_remittances,
    resolve_rq_frequency,
    set_rq_remittance_status,
)

# One representative Quebec pay line's figures, chosen so per-period sums are
# trivial to assert. For a QC line ``provincial_tax`` is the Québec income tax,
# ``cpp`` is QPP, ``cpp2`` is QPP2, ``qpip``/``employer_qpip`` are the QPIP
# premiums. Employer QPP = employee QPP (matched), so both come from ``cpp``.
_GROSS = Decimal("1000.00")
_QC_TAX = Decimal("120.00")
_QPP = Decimal("63.00")
_QPP2 = Decimal("0.00")
_QPIP = Decimal("4.30")
_EMPLOYER_QPIP = Decimal("6.02")
_EI = Decimal("13.00")
_NET = Decimal("799.70")  # 1000 - 120 - 63 - 0 - 13 - 4.30

# Per-line RQ total with no FSS rate set:
#   120 + 63 + 63 + 0 + 0 + 4.30 + 6.02 = 256.32
_LINE_TOTAL_NO_FSS = Decimal("256.32")


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    """Create one active Quebec employee and return its id."""
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jean",
            last_name="Tremblay",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="QC",
            pay_period=12,
            pay_rate=_GROSS,
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
        ),
        db_path=initialized_db,
    )
    assert employee.id is not None
    return employee.id


def _add_run(
    db_path: Path,
    employee_id: int,
    *,
    pay_date: date,
    line_count: int = 1,
    origin: str = "native",
    status: str = "finalized",
    province: str = "QC",
) -> int:
    """Insert a run (default finalized native QC) with ``line_count`` identical lines."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, edition_id, "
                " origin, import_batch_id, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    12,
                    None,
                    origin,
                    None,
                    status,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            assert run_id is not None
            for _ in range(line_count):
                insert_pay_line(
                    conn,
                    PayLine(
                        pay_run_id=run_id,
                        employee_id=employee_id,
                        origin=origin,
                        gross=_GROSS,
                        bonus=Decimal("0"),
                        federal_tax=Decimal("90.00"),
                        provincial_tax=_QC_TAX,
                        cpp=_QPP,
                        cpp2=_QPP2,
                        ei=_EI,
                        net=_NET,
                        qpip=_QPIP,
                        # Imported lines carry no employer-side amounts
                        # (transcribed, never recomputed), mirroring imports.py.
                        employer_qpip=_EMPLOYER_QPIP if origin == "native" else Decimal("0"),
                        employer_cpp=_QPP if origin == "native" else Decimal("0"),
                        employer_cpp2=_QPP2 if origin == "native" else Decimal("0"),
                        employer_ei=Decimal("18.20") if origin == "native" else Decimal("0"),
                        td1_federal_claim_code=1,
                        td1_provincial_claim_code=1,
                        province_of_employment=province,
                    ),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return run_id


# ── Frequency resolution ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("annual", ANNUAL),
        ("Annually", ANNUAL),
        ("quarterly", QUARTERLY),
        ("Monthly", MONTHLY),
        ("regular", MONTHLY),
        ("twice-monthly", TWICE_MONTHLY),
        ("Semi-Monthly", TWICE_MONTHLY),
        ("weekly", WEEKLY),
    ],
)
def test_resolve_rq_frequency_supported(value: str, expected: str) -> None:
    assert resolve_rq_frequency(value) == expected


@pytest.mark.parametrize("value", [None, "", "   ", "threshold 1", "fortnightly"])
def test_resolve_rq_frequency_blank_or_unknown_raises(value: str | None) -> None:
    with pytest.raises(UnsupportedRqRemitterFrequencyError):
        resolve_rq_frequency(value)


# ── Period / due-date arithmetic ────────────────────────────────────────────


def test_annual_period_bounds_and_due_date() -> None:
    periods = periods_for_year(2026, ANNUAL)
    assert len(periods) == 1
    annual = periods[0]
    assert annual.label == "2026"
    assert annual.period_start == date(2026, 1, 1)
    assert annual.period_end == date(2026, 12, 31)
    # Due January 15 of the following year (Fri — no roll).
    assert annual.due_date == date(2027, 1, 15)


def test_monthly_periods_bounds_and_due_dates() -> None:
    periods = periods_for_year(2026, MONTHLY)
    assert len(periods) == 12
    january = periods[0]
    assert january.label == "2026-01"
    assert january.period_end == date(2026, 1, 31)
    # Feb 15 2026 is a Sunday → rolls to Monday Feb 16.
    assert january.due_date == date(2026, 2, 16)
    assert periods[11].due_date == date(2027, 1, 15)  # December → Jan 15


def test_quarterly_periods_due_dates() -> None:
    periods = periods_for_year(2026, QUARTERLY)
    assert [p.label for p in periods] == ["2026-Q1", "2026-Q2", "2026-Q3", "2026-Q4"]
    assert periods[0].due_date == date(2026, 4, 15)
    assert periods[3].due_date == date(2027, 1, 15)


def test_twice_monthly_periods_bounds_and_due_dates() -> None:
    periods = periods_for_year(2026, TWICE_MONTHLY)
    assert len(periods) == 24
    march = [p for p in periods if p.label.startswith("2026-03")]
    assert [p.label for p in march] == ["2026-03-1", "2026-03-2"]
    assert march[0].period_end == date(2026, 3, 15)
    assert march[0].due_date == date(2026, 3, 25)  # 25th same month
    assert march[1].period_start == date(2026, 3, 16)
    assert march[1].due_date == date(2026, 4, 10)  # 10th next month


def test_weekly_due_date_uses_quebec_calendar_saint_jean_baptiste() -> None:
    """A weekly due date crossing June 24 must use the QUEBEC holiday calendar.

    The June 15-21 sub-period ends Sunday June 21 2026; its due date is the 3rd
    working day after. June 24 (Saint-Jean-Baptiste) is a Quebec statutory holiday,
    so the Quebec calendar skips it and the 3rd working day is Thursday June 25.
    The federal (CRA) calendar — which does NOT observe Saint-Jean-Baptiste —
    would instead land on June 24, proving the RQ path uses the Quebec view.
    """
    periods = periods_for_year(2026, WEEKLY)
    june_third = next(p for p in periods if p.label == "2026-06-3")
    assert june_third.period_start == date(2026, 6, 15)
    assert june_third.period_end == date(2026, 6, 21)
    # Quebec calendar (correct): skips Saint-Jean-Baptiste, lands on June 25.
    assert june_third.due_date == date(2026, 6, 25)
    # Guard: the federal calendar would have given June 24 — the QC path must not.
    assert add_working_days(date(2026, 6, 21), 3, for_quebec=False) == date(2026, 6, 24)
    assert june_third.due_date != add_working_days(date(2026, 6, 21), 3, for_quebec=False)


def test_period_for_pay_date_maps_correctly() -> None:
    assert period_for_pay_date(date(2026, 2, 20), ANNUAL).label == "2026"
    assert period_for_pay_date(date(2026, 2, 20), MONTHLY).label == "2026-02"
    assert period_for_pay_date(date(2026, 8, 3), QUARTERLY).label == "2026-Q3"
    assert period_for_pay_date(date(2026, 3, 10), TWICE_MONTHLY).label == "2026-03-1"
    assert period_for_pay_date(date(2026, 3, 20), TWICE_MONTHLY).label == "2026-03-2"
    assert period_for_pay_date(date(2026, 3, 18), WEEKLY).label == "2026-03-3"


# ── Aggregation ─────────────────────────────────────────────────────────────


def test_compute_monthly_reconciles_to_stored_qc_lines(
    initialized_db: Path, employee_id: int
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))

    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    january = summaries[0]
    assert january.period.label == "2026-01"
    assert january.quebec_income_tax == _QC_TAX
    assert january.qpp_employee == _QPP
    assert january.qpp_employer == _QPP  # employer QPP = employee QPP
    assert january.qpp2_employee == _QPP2
    assert january.qpp2_employer == _QPP2
    assert january.qpip_employee == _QPIP
    assert january.qpip_employer == _EMPLOYER_QPIP
    assert january.fss == Decimal("0")  # no rate set
    assert january.total_remittance == _LINE_TOTAL_NO_FSS
    assert january.run_count == 1
    assert january.line_count == 1


def test_fss_zero_when_rate_unset(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 5, 15))
    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    assert summaries[0].fss == Decimal("0")
    assert summaries[0].total_remittance == _LINE_TOTAL_NO_FSS


def test_fss_applied_at_operator_rate(initialized_db: Path, employee_id: int) -> None:
    # Two identical QC lines in one month → FSS base = 2000; rate 1.65% → 33.00.
    save_app_settings(AppSettings(fss_rate=Decimal("1.65")), db_path=initialized_db)
    _add_run(initialized_db, employee_id, pay_date=date(2026, 3, 15), line_count=2)

    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    march = summaries[0]
    assert march.line_count == 2
    assert march.fss == Decimal("33.00")  # 1.65% of 2000.00
    # 2 x 256.32 + 33.00
    assert march.total_remittance == Decimal("545.64")


def test_fss_rounds_to_the_cent(initialized_db: Path, employee_id: int) -> None:
    # A rate that produces sub-cent precision must round HALF_UP to cents.
    # 1.234% of 1000.00 = 12.34.
    save_app_settings(AppSettings(fss_rate=Decimal("1.234")), db_path=initialized_db)
    _add_run(initialized_db, employee_id, pay_date=date(2026, 4, 15))
    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    assert summaries[0].fss == Decimal("12.34")


def test_non_quebec_lines_are_excluded(initialized_db: Path, employee_id: int) -> None:
    # An Ontario line must not feed the RQ remittance (province filter).
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 20), province="QC")
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 25), province="ON")

    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    assert summaries[0].line_count == 1
    assert summaries[0].total_remittance == _LINE_TOTAL_NO_FSS


def test_imported_qc_lines_are_excluded(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 31), origin="imported")

    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    assert summaries[0].line_count == 1


def test_include_imported_opts_in_imported_qc_lines(initialized_db: Path, employee_id: int) -> None:
    """Imported QC entries are excluded by default but can be
    opted in. The transcribed employee-side figures are summed; employer QPP/QPP2
    is still matched (derived from the transcribed employee amount), while
    employer QPIP is 0 (imported lines carry no stored employer QPIP)."""
    _add_run(initialized_db, employee_id, pay_date=date(2026, 3, 15), origin="imported")

    # Default: imported excluded — no QC activity to remit.
    assert compute_rq_remittances(2026, MONTHLY, db_path=initialized_db) == []

    # Opt-in: the imported QC line contributes.
    included = compute_rq_remittances(2026, MONTHLY, include_imported=True, db_path=initialized_db)
    assert len(included) == 1
    s = included[0]
    assert s.line_count == 1
    assert s.quebec_income_tax == _QC_TAX
    assert s.qpp_employee == _QPP
    assert s.qpp_employer == _QPP  # employer QPP matched (derived, not stored)
    assert s.qpip_employee == _QPIP
    assert s.qpip_employer == Decimal("0")  # imported carries no employer QPIP
    # 120.00 + 63.00 + 63.00 + 0 + 0 + 4.30 + 0 (FSS unset) = 250.30
    assert s.total_remittance == Decimal("250.30")


def test_draft_qc_runs_are_excluded(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 20), status="draft")

    summaries = compute_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    assert summaries[0].line_count == 1


def test_quarterly_groups_a_quarter(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 2, 15))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 3, 15))

    quarterly = compute_rq_remittances(2026, QUARTERLY, db_path=initialized_db)
    assert len(quarterly) == 1
    q1 = quarterly[0]
    assert q1.period.label == "2026-Q1"
    assert q1.run_count == 3
    assert q1.line_count == 3
    assert q1.total_remittance == Decimal("768.96")  # 3 x 256.32


def test_unsupported_frequency_raises(initialized_db: Path) -> None:
    with pytest.raises(UnsupportedRqRemitterFrequencyError):
        compute_rq_remittances(2026, "biweekly", db_path=initialized_db)  # type: ignore[arg-type]


# ── Persistence + status tracking ───────────────────────────────────────────


def test_refresh_persists_rows(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)

    stored = list_rq_remittances(2026, db_path=initialized_db)
    assert len(stored) == 1
    assert stored[0].period_label == "2026-01"
    assert stored[0].due_date == date(2026, 2, 16)  # Feb 15 is a Sunday → rolls
    assert stored[0].total_remittance == _LINE_TOTAL_NO_FSS
    assert stored[0].fss == Decimal("0")
    assert stored[0].status == "pending"


def test_status_survives_recompute(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    set_rq_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)

    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 5))
    merged = refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)

    january = next(s for s in merged if s.period.label == "2026-01")
    assert january.status == "remitted"
    assert january.total_remittance == Decimal("512.64")  # two lines now
    assert list_rq_remittances(2026, db_path=initialized_db)[0].status == "remitted"


def _unfinalize_run(db_path: Path, run_id: int) -> None:
    """Un-finalize a run so its period no longer has a contributing native line."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            execute(conn, "UPDATE pay_run SET status = 'draft' WHERE id = ?", (run_id,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def test_refresh_deletes_stale_pending_row_when_activity_removed(
    initialized_db: Path, employee_id: int
) -> None:
    """A pending period that loses all activity is reconciled
    away — the RQ path must not linger with stale rows any more than the CRA one.
    """
    run_id = _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    labels = [r.period_label for r in list_rq_remittances(2026, db_path=initialized_db)]
    assert labels == ["2026-01"]

    _unfinalize_run(initialized_db, run_id)
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)

    assert list_rq_remittances(2026, db_path=initialized_db) == []


def test_refresh_keeps_remitted_stale_row(initialized_db: Path, employee_id: int) -> None:
    """A period already marked remitted survives the reconcile
    even after it loses all activity (delete-pending, keep-remitted)."""
    run_id = _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    set_rq_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)

    _unfinalize_run(initialized_db, run_id)
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)

    stored = list_rq_remittances(2026, db_path=initialized_db)
    assert len(stored) == 1
    assert stored[0].period_label == "2026-01"
    assert stored[0].status == "remitted"


def test_set_status_rejects_unknown_status(initialized_db: Path, employee_id: int) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_rq_remittances(2026, MONTHLY, db_path=initialized_db)
    with pytest.raises(ValueError):
        set_rq_remittance_status(2026, "2026-01", "paid", db_path=initialized_db)


def test_set_status_unknown_period_raises(initialized_db: Path) -> None:
    from payette.services import RqRemittanceServiceError

    with pytest.raises(RqRemittanceServiceError):
        set_rq_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)
