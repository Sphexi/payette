"""Tests for the source-deduction remittance service.

Covers the remitter-frequency resolution and period/due-date arithmetic, the
per-period aggregation over finalized native lines (including the employer
CPP/CPP2/EI portions), the exclusion of imported lines, and the
persist-and-track (pending/remitted) status flow. Money is asserted exactly in
:class:`~decimal.Decimal`.

Finalized native runs are built by inserting ``pay_run``/``pay_line`` rows
directly (via the shared persistence helpers) so several pay dates across a
quarter can be set up with precise, round figures; one test also drives the real
pay-run service end-to-end to confirm the stored employer columns feed through.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute
from payette.models import Employee
from payette.models.payrun import PayLine
from payette.services import (
    MONTHLY,
    QUARTERLY,
    THRESHOLD_1,
    THRESHOLD_2,
    UnsupportedRemitterFrequencyError,
    compute_remittances,
    create_employee,
    list_remittances,
    period_for_pay_date,
    periods_for_year,
    refresh_remittances,
    resolve_frequency,
    set_remittance_status,
)
from payette.services.payruns import insert_pay_line

# One representative pay line's figures, chosen so per-period sums are trivial to
# assert. employer_cpp == cpp, employer_cpp2 == cpp2, employer_ei == ei x 1.4.
_GROSS = Decimal("1000.00")
_FED = Decimal("100.00")
_PROV = Decimal("50.00")
_CPP = Decimal("55.00")
_CPP2 = Decimal("0.00")
_EI = Decimal("16.00")
_EMPLOYER_EI = Decimal("22.40")  # 16.00 x 1.4
_NET = Decimal("779.00")  # 1000 - 100 - 50 - 55 - 0 - 16


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    """Create one active employee and return its id."""
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jane",
            last_name="Doe",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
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


def _add_finalized_native_run(
    db_path: Path,
    employee_id: int,
    *,
    pay_date: date,
    line_count: int = 1,
    origin: str = "native",
    status: str = "finalized",
    province: str = "ON",
) -> int:
    """Insert a native run (default finalized) with ``line_count`` identical lines.

    ``province`` sets each line's ``province_of_employment`` (defaults to Ontario);
    pass ``"QC"`` to exercise the Quebec CRA-remittance exclusion (R1).
    """
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            edition = None
            import_batch_id = None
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
                    edition,
                    origin,
                    import_batch_id,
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
                        federal_tax=_FED,
                        provincial_tax=_PROV,
                        cpp=_CPP,
                        cpp2=_CPP2,
                        ei=_EI,
                        net=_NET,
                        # Imported lines carry no employer-side amounts
                        # (transcribed, never recomputed), mirroring imports.py.
                        employer_cpp=_CPP if origin == "native" else Decimal("0"),
                        employer_cpp2=_CPP2 if origin == "native" else Decimal("0"),
                        employer_ei=_EMPLOYER_EI if origin == "native" else Decimal("0"),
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
        ("monthly", MONTHLY),
        ("Monthly", MONTHLY),
        ("regular", MONTHLY),
        ("  Regular  ", MONTHLY),
        ("quarterly", QUARTERLY),
        ("Quarterly", QUARTERLY),
    ],
)
def test_resolve_frequency_supported(value: str, expected: str) -> None:
    assert resolve_frequency(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Threshold 1", THRESHOLD_1),
        ("threshold1", THRESHOLD_1),
        ("Accelerated 1", THRESHOLD_1),
        ("threshold 2", THRESHOLD_2),
        ("Accelerated Threshold 2", THRESHOLD_2),
    ],
)
def test_resolve_frequency_accelerated_tiers(value: str, expected: str) -> None:
    assert resolve_frequency(value) == expected


@pytest.mark.parametrize("value", [None, "", "   ", "weekly", "annually", "accelerated"])
def test_resolve_frequency_blank_ambiguous_or_unknown_raises(value: str | None) -> None:
    # A bare "accelerated" is ambiguous (Threshold 1 vs 2) and must be named.
    with pytest.raises(UnsupportedRemitterFrequencyError):
        resolve_frequency(value)


# ── Period / due-date arithmetic ────────────────────────────────────────────


def test_monthly_periods_bounds_and_due_dates() -> None:
    periods = periods_for_year(2026, MONTHLY)
    assert len(periods) == 12

    january = periods[0]
    assert january.label == "2026-01"
    assert january.period_start == date(2026, 1, 1)
    assert january.period_end == date(2026, 1, 31)
    # Due the 15th of the following month — Feb 15 2026 is a Sunday, so it rolls to
    # the next business day, Monday Feb 16 (T4001 next-business-day rule, G3).
    assert january.due_date == date(2026, 2, 16)

    february = periods[1]
    assert february.period_end == date(2026, 2, 28)  # 2026 is not a leap year

    december = periods[11]
    assert december.label == "2026-12"
    assert december.period_end == date(2026, 12, 31)
    # December's remittance is due Jan 15 2027 (a Friday — no roll needed).
    assert december.due_date == date(2027, 1, 15)


def test_quarterly_periods_bounds_and_due_dates() -> None:
    periods = periods_for_year(2026, QUARTERLY)
    assert [p.label for p in periods] == ["2026-Q1", "2026-Q2", "2026-Q3", "2026-Q4"]

    q1 = periods[0]
    assert q1.period_start == date(2026, 1, 1)
    assert q1.period_end == date(2026, 3, 31)
    assert q1.due_date == date(2026, 4, 15)

    q2 = periods[1]
    assert q2.due_date == date(2026, 7, 15)

    q3 = periods[2]
    assert q3.due_date == date(2026, 10, 15)

    q4 = periods[3]
    assert q4.period_start == date(2026, 10, 1)
    assert q4.period_end == date(2026, 12, 31)
    # Q4 is due the 15th of the following January.
    assert q4.due_date == date(2027, 1, 15)


def test_period_for_pay_date_maps_correctly() -> None:
    assert period_for_pay_date(date(2026, 2, 20), MONTHLY).label == "2026-02"
    assert period_for_pay_date(date(2026, 2, 20), QUARTERLY).label == "2026-Q1"
    assert period_for_pay_date(date(2026, 8, 3), QUARTERLY).label == "2026-Q3"
    assert period_for_pay_date(date(2026, 12, 31), QUARTERLY).label == "2026-Q4"


# ── Aggregation ─────────────────────────────────────────────────────────────


def test_compute_monthly_totals_include_employer_portions(
    initialized_db: Path, employee_id: int
) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))

    summaries = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    january = summaries[0]
    assert january.period.label == "2026-01"
    assert january.total_tax == Decimal("150.00")  # 100 + 50
    assert january.cpp_employee == Decimal("55.00")
    assert january.cpp_employer == Decimal("55.00")
    assert january.cpp2_employee == Decimal("0.00")
    assert january.cpp2_employer == Decimal("0.00")
    assert january.ei_employee == Decimal("16.00")
    assert january.ei_employer == Decimal("22.40")
    # 150 + 55 + 55 + 0 + 0 + 16 + 22.40
    assert january.total_remittance == Decimal("298.40")
    assert january.run_count == 1
    assert january.line_count == 1


def test_compute_across_a_quarter_monthly_and_quarterly(
    initialized_db: Path, employee_id: int
) -> None:
    # One run per month across Q1, two lines in March.
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 2, 15))
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 15), line_count=2)

    monthly = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert [s.period.label for s in monthly] == ["2026-01", "2026-02", "2026-03"]
    assert monthly[0].line_count == 1
    assert monthly[2].line_count == 2
    assert monthly[2].total_remittance == Decimal("596.80")  # 2 x 298.40

    quarterly = compute_remittances(2026, QUARTERLY, db_path=initialized_db)
    assert len(quarterly) == 1
    q1 = quarterly[0]
    assert q1.period.label == "2026-Q1"
    assert q1.run_count == 3
    assert q1.line_count == 4  # 1 + 1 + 2
    # Four identical lines: 4 x 298.40.
    assert q1.total_remittance == Decimal("1193.60")
    assert q1.total_tax == Decimal("600.00")
    assert q1.ei_employer == Decimal("89.60")  # 4 x 22.40


def test_imported_lines_are_excluded(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    # An imported run in the same month must not affect the remittance total.
    _add_finalized_native_run(
        initialized_db,
        employee_id,
        pay_date=date(2026, 1, 31),
        origin="imported",
    )

    summaries = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    assert summaries[0].line_count == 1
    assert summaries[0].total_remittance == Decimal("298.40")


def test_include_imported_opts_in_imported_lines(initialized_db: Path, employee_id: int) -> None:
    """Imported entries are excluded by default but can be opted
    in. An opted-in imported line contributes only its transcribed employee-side
    figures — no employer CPP/EI match (imported employer amounts are 0)."""
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    _add_finalized_native_run(
        initialized_db, employee_id, pay_date=date(2026, 1, 31), origin="imported"
    )

    # Default: imported excluded — native line only.
    default = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(default) == 1
    assert default[0].line_count == 1
    assert default[0].total_remittance == Decimal("298.40")

    # Opt-in: the imported line is summed too. Its CRA contribution is federal 100
    # + provincial 50 + CPP 55 (employee) + EI 16 (employee) = 221.00 — no employer
    # portion, because imported lines carry none.
    included = compute_remittances(2026, MONTHLY, include_imported=True, db_path=initialized_db)
    assert len(included) == 1
    assert included[0].line_count == 2
    assert included[0].total_remittance == Decimal("298.40") + Decimal("221.00")


def test_quebec_line_excludes_provincial_tax_and_qpp_from_cra_remittance(
    initialized_db: Path, employee_id: int
) -> None:
    """A QC line contributes only its federal tax + EI to the CRA remittance (R1).

    A mixed employer pays an Ontario line and a Quebec line in the same month. The
    QC line's ``provincial_tax`` (Quebec income tax) and ``cpp``/``cpp2`` (QPP/QPP2)
    belong to Revenu Québec and must be excluded from the CRA total, while its
    federal tax and EI (employee and employer) still count. The Ontario line
    contributes every component, unchanged.
    """
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_finalized_native_run(
        initialized_db, employee_id, pay_date=date(2026, 1, 20), province="QC"
    )

    summaries = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    january = summaries[0]
    assert january.line_count == 2

    # Income tax: ON fed 100 + ON prov 50 + QC fed 100 = 250 (QC prov 50 excluded).
    assert january.total_tax == Decimal("250.00")
    # CPP: only the ON line contributes (QC QPP is Revenu Québec's).
    assert january.cpp_employee == Decimal("55.00")
    assert january.cpp_employer == Decimal("55.00")
    assert january.cpp2_employee == Decimal("0.00")
    assert january.cpp2_employer == Decimal("0.00")
    # EI: both lines count (Quebec pays reduced-rate federal EI to the CRA).
    assert january.ei_employee == Decimal("32.00")  # 16 + 16
    assert january.ei_employer == Decimal("44.80")  # 22.40 + 22.40
    # ON 298.40 + QC (100 fed + 16 EI + 22.40 employer EI = 138.40) = 436.80.
    assert january.total_remittance == Decimal("436.80")


def test_all_quebec_period_remits_only_federal_tax_and_ei(
    initialized_db: Path, employee_id: int
) -> None:
    """An all-Quebec period owes the CRA only federal tax + EI (both sides) (R1)."""
    _add_finalized_native_run(
        initialized_db, employee_id, pay_date=date(2026, 5, 15), province="QC"
    )

    summaries = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    may = summaries[0]
    assert may.total_tax == Decimal("100.00")  # federal only, QC provincial excluded
    assert may.cpp_employee == Decimal("0.00")
    assert may.cpp_employer == Decimal("0.00")
    assert may.cpp2_employee == Decimal("0.00")
    assert may.cpp2_employer == Decimal("0.00")
    assert may.ei_employee == Decimal("16.00")
    assert may.ei_employer == Decimal("22.40")
    assert may.total_remittance == Decimal("138.40")  # 100 + 16 + 22.40


def test_draft_native_runs_are_excluded(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    _add_finalized_native_run(
        initialized_db,
        employee_id,
        pay_date=date(2026, 1, 20),
        status="draft",
    )

    summaries = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert len(summaries) == 1
    assert summaries[0].line_count == 1


def test_only_periods_with_activity_are_returned(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 5, 15))
    summaries = compute_remittances(2026, MONTHLY, db_path=initialized_db)
    assert [s.period.label for s in summaries] == ["2026-05"]


# ── Persistence + status tracking ───────────────────────────────────────────


def test_refresh_persists_rows(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)

    stored = list_remittances(2026, db_path=initialized_db)
    assert len(stored) == 1
    assert stored[0].period_label == "2026-01"
    assert stored[0].due_date == date(2026, 2, 16)  # Feb 15 is a Sunday → rolls (G3)
    assert stored[0].total_remittance == Decimal("298.40")
    assert stored[0].status == "pending"


def test_status_survives_recompute(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)
    set_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)

    # A second run lands in January and we recompute — the mark must persist and
    # the figures must update.
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 5))
    merged = refresh_remittances(2026, MONTHLY, db_path=initialized_db)

    january = next(s for s in merged if s.period.label == "2026-01")
    assert january.status == "remitted"
    assert january.total_remittance == Decimal("596.80")  # two lines now
    assert list_remittances(2026, db_path=initialized_db)[0].status == "remitted"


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
    """A pending period that loses all its activity is reconciled away.

    Before the fix, ``refresh_remittances`` only upserted computed periods and
    never deleted, so a period whose only run was later reversed/un-finalized
    kept a stale (hidden) row. It must now be removed.
    """
    run_id = _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)
    assert [r.period_label for r in list_remittances(2026, db_path=initialized_db)] == ["2026-01"]

    _unfinalize_run(initialized_db, run_id)
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)

    # Nothing left to remit for January — the stale pending row is gone.
    assert list_remittances(2026, db_path=initialized_db) == []


def test_refresh_deletes_stale_pending_rows_on_frequency_change(
    initialized_db: Path, employee_id: int
) -> None:
    """Switching remitter frequency re-labels periods; the orphaned rows
    from the prior frequency are reconciled away."""
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)
    assert [r.period_label for r in list_remittances(2026, db_path=initialized_db)] == ["2026-01"]

    refresh_remittances(2026, QUARTERLY, db_path=initialized_db)
    # The stale monthly "2026-01" pending row is gone; only the quarterly row remains.
    assert [r.period_label for r in list_remittances(2026, db_path=initialized_db)] == ["2026-Q1"]


def test_refresh_keeps_remitted_stale_row(initialized_db: Path, employee_id: int) -> None:
    """A period already marked remitted survives the reconcile even after
    it loses all activity — the operator's record that money was sent must not
    vanish (the "delete pending, keep remitted" design decision)."""
    run_id = _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)
    set_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)

    _unfinalize_run(initialized_db, run_id)
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)

    stored = list_remittances(2026, db_path=initialized_db)
    assert len(stored) == 1
    assert stored[0].period_label == "2026-01"
    assert stored[0].status == "remitted"


def test_set_status_rejects_unknown_status(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 30))
    refresh_remittances(2026, MONTHLY, db_path=initialized_db)
    with pytest.raises(ValueError):
        set_remittance_status(2026, "2026-01", "paid", db_path=initialized_db)


def test_set_status_unknown_period_raises(initialized_db: Path) -> None:
    from payette.services import RemittanceServiceError

    with pytest.raises(RemittanceServiceError):
        set_remittance_status(2026, "2026-01", "remitted", db_path=initialized_db)


# ── End-to-end seam (real pay-run service → remittance) ─────────────────────


def test_end_to_end_from_finalized_native_run(
    initialized_db: Path, employee_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run finalized through the real service feeds the remittance correctly.

    Confirms the employer-side columns the pay-run path stores (CPP matched, EI
    x 1.4) are exactly what the remittance aggregation reports.
    """
    from payette.engine.editions import Edition, register_edition
    from payette.engine.interface import DeductionRequest, DeductionResponse
    from payette.services import create_native_draft, finalize_run
    from payette.services import payruns as payruns_module

    def _stub_calculate(
        req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
    ) -> DeductionResponse:
        return DeductionResponse(
            federal_tax=Decimal("100.00"),
            provincial_tax=Decimal("50.00"),
            total_tax=Decimal("150.00"),
            cpp_total=Decimal("55.00"),
            cpp_base_portion=Decimal("55.00"),
            cpp2=Decimal("0.00"),
            ei_premium=Decimal("16.00"),
            total_deductions=Decimal("221.00"),
            bonus_tax=None,
            annual_taxable_income=Decimal("0"),
            basic_federal_tax=Decimal("0"),
            annual_federal_tax=Decimal("0"),
            basic_provincial_tax=Decimal("0"),
            annual_provincial_tax=Decimal("0"),
        )

    register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)
    # The employer EI multiplier is edition-sourced through the boundary;
    # stub it so this end-to-end test needs no on-disk edition data.
    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))

    result = create_native_draft(
        pay_date=date(2026, 3, 31),
        period_start=date(2026, 3, 1),
        period_end=date(2026, 3, 31),
        pay_period=12,
        db_path=initialized_db,
    )
    finalize_run(result.run.id, db_path=initialized_db)

    summaries = compute_remittances(2026, QUARTERLY, db_path=initialized_db)
    assert len(summaries) == 1
    q1 = summaries[0]
    assert q1.total_tax == Decimal("150.00")
    assert q1.cpp_employee == q1.cpp_employer == Decimal("55.00")
    assert q1.ei_employee == Decimal("16.00")
    assert q1.ei_employer == Decimal("22.40")  # 16.00 x 1.4
    assert q1.total_remittance == Decimal("298.40")


# ── Accelerated remitters (Threshold 1 / Threshold 2) ─────────────────────────


def test_threshold1_periods_bounds_and_due_dates() -> None:
    periods = periods_for_year(2026, THRESHOLD_1)
    assert len(periods) == 24  # two per month
    # March: 1st-15th due the 25th; 16th-end due the 10th of April.
    march = [p for p in periods if p.label.startswith("2026-03")]
    assert [p.label for p in march] == ["2026-03-1", "2026-03-2"]
    assert march[0].period_start == date(2026, 3, 1)
    assert march[0].period_end == date(2026, 3, 15)
    assert march[0].due_date == date(2026, 3, 25)  # Wednesday, no roll
    assert march[1].period_start == date(2026, 3, 16)
    assert march[1].period_end == date(2026, 3, 31)
    assert march[1].due_date == date(2026, 4, 10)  # Friday, no roll


def test_threshold2_periods_bounds_and_due_dates() -> None:
    periods = periods_for_year(2026, THRESHOLD_2)
    assert len(periods) == 48  # four per month
    march = [p for p in periods if p.label.startswith("2026-03")]
    assert [p.label for p in march] == ["2026-03-1", "2026-03-2", "2026-03-3", "2026-03-4"]
    assert [(p.period_start.day, p.period_end.day) for p in march] == [
        (1, 7),
        (8, 14),
        (15, 21),
        (22, 31),
    ]
    # Due the 3rd working day after each period end (T4001).
    assert march[0].due_date == date(2026, 3, 11)
    assert march[3].due_date == date(2026, 4, 7)  # after Mar 31, skipping Easter


def test_period_for_pay_date_accelerated() -> None:
    assert period_for_pay_date(date(2026, 3, 10), THRESHOLD_1).label == "2026-03-1"
    assert period_for_pay_date(date(2026, 3, 20), THRESHOLD_1).label == "2026-03-2"
    assert period_for_pay_date(date(2026, 3, 5), THRESHOLD_2).label == "2026-03-1"
    assert period_for_pay_date(date(2026, 3, 12), THRESHOLD_2).label == "2026-03-2"
    assert period_for_pay_date(date(2026, 3, 18), THRESHOLD_2).label == "2026-03-3"
    assert period_for_pay_date(date(2026, 3, 28), THRESHOLD_2).label == "2026-03-4"


def test_compute_threshold1_groups_by_half_month(initialized_db: Path, employee_id: int) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 10))
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 20))
    summaries = compute_remittances(2026, THRESHOLD_1, db_path=initialized_db)
    assert [s.period.label for s in summaries] == ["2026-03-1", "2026-03-2"]
