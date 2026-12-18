"""Offline tests for the native pay-run service (``services/payruns``).

These exercise the service's orchestration — gross computation, YTD aggregation,
CPP pensionable-month derivation, the income-tax storage split, employer-side
amounts, draft/finalize lifecycle, idempotency, net reconciliation, and the
reversing-adjustment correction path — against a real migrated SQLite database.

The calculation boundary is stubbed via monkeypatch (a deterministic, recording
stand-in), so these run fast and offline in CI. The engine's *numeric* penny
correctness is covered separately by the ``network``-marked cross-checks
(``tests/test_engine_crosscheck.py``, and
``tests/test_payruns_crosscheck.py`` for the end-to-end cap behaviour).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute
from payette.engine.editions import Edition, NoEditionError, NoEditionForYearError, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee, LineInput
from payette.services import (
    DuplicateFinalizedRunError,
    InconsistentLineError,
    MissingHoursError,
    ReversibleRunError,
    RunNotDraftError,
    create_employee,
    create_native_draft,
    create_reversing_adjustment,
    finalize_run,
    get_lines,
    get_run,
    list_runs,
    pensionable_months,
    ytd_totals,
)
from payette.services import payruns as payruns_module


def _employee(**overrides: object) -> Employee:
    """Build a valid baseline (salaried, working-age) employee."""
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": "046454286",
        "date_of_birth": date(1990, 3, 4),
        "province_of_employment": "ON",
        "pay_period": 26,
        "pay_rate": Decimal("2500.00"),
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


class _RecordingEngine:
    """A deterministic stand-in for the calculation boundary that records calls.

    Returns fixed per-period amounts (plus a bonus tax when a bonus is present)
    so the service's storage/YTD/reconciliation logic can be asserted exactly,
    while capturing every :class:`DeductionRequest` for YTD-carry assertions.
    """

    def __init__(self) -> None:
        self.requests: list[DeductionRequest] = []

    def __call__(
        self,
        req: DeductionRequest,
        edition: Edition,
        *,
        cra_data_dir: Path | None = None,
    ) -> DeductionResponse:
        self.requests.append(req)
        fed = Decimal("100.00")
        prov = Decimal("50.00")
        total_tax = fed + prov + req.additional_tax
        cpp = Decimal("55.00")
        cpp2 = Decimal("0.00")
        ei = Decimal("16.00")
        bonus_tax = Decimal("20.00") if req.bonus > 0 else None
        total = total_tax + cpp + cpp2 + ei + (bonus_tax or Decimal("0"))
        return DeductionResponse(
            federal_tax=fed,
            provincial_tax=prov,
            total_tax=total_tax,
            cpp_total=cpp,
            cpp_base_portion=cpp,
            cpp2=cpp2,
            ei_premium=ei,
            total_deductions=total,
            bonus_tax=bonus_tax,
            annual_taxable_income=Decimal("0"),
            basic_federal_tax=Decimal("0"),
            annual_federal_tax=Decimal("0"),
            basic_provincial_tax=Decimal("0"),
            annual_provincial_tax=Decimal("0"),
        )


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _RecordingEngine:
    """Install the recording engine stub in place of the real boundary."""
    stub = _RecordingEngine()
    monkeypatch.setattr(payruns_module, "calculate", stub)
    # The employer-side EI multiplier is edition-sourced through the boundary;
    # stub it too so the service tests don't need on-disk edition data.
    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))
    return stub


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    """Register a 2026-01 edition so ``resolve`` finds one for 2026 pay dates."""
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _insert_imported_line(
    db_path: Path,
    *,
    employee_id: int,
    pay_date: date,
    cpp: str = "40.00",
    cpp2: str = "0.00",
    ei: str = "12.00",
    gross: str = "2000.00",
) -> None:
    """Insert a minimal finalized imported run + line for YTD tests."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        batch = execute(
            conn,
            "INSERT INTO import_batch (source, tax_year, imported_at, row_count) "
            "VALUES ('csv', ?, ?, 1)",
            (pay_date.year, "2026-01-01T00:00:00+00:00"),
        )
        run = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, origin, import_batch_id, "
            " status, created_at) "
            "VALUES (?, ?, ?, 26, 'imported', ?, 'finalized', ?)",
            (
                pay_date.isoformat(),
                pay_date.isoformat(),
                pay_date.isoformat(),
                batch.lastrowid,
                "2026-01-01T00:00:00+00:00",
            ),
        )
        execute(
            conn,
            "INSERT INTO pay_line "
            "(pay_run_id, employee_id, origin, gross, federal_tax, provincial_tax, "
            " cpp, cpp2, ei, net, td1_federal_claim_code, td1_provincial_claim_code, "
            " province_of_employment) "
            "VALUES (?, ?, 'imported', ?, '0', '0', ?, ?, ?, '0', 1, 1, 'ON')",
            (run.lastrowid, employee_id, gross, cpp, cpp2, ei),
        )
        conn.execute("COMMIT")


# ── pensionable_months (PM) ───────────────────────────────────────────────────


class TestPensionableMonths:
    def test_normal_working_age_is_twelve(self) -> None:
        assert pensionable_months(date(1990, 3, 4), 2026) == 12

    def test_turning_18_starts_month_after_birthday(self) -> None:
        # Turns 18 in March 2026 → contributes Apr-Dec = 9 months.
        assert pensionable_months(date(2008, 3, 15), 2026) == 9

    def test_turning_18_in_december_gives_zero(self) -> None:
        # Turns 18 in Dec → contributions start next January → 0 this year.
        assert pensionable_months(date(2008, 12, 10), 2026) == 0

    def test_turning_70_stops_in_birthday_month(self) -> None:
        # Turns 70 in September 2026 → contributes Jan-Sep = 9 months.
        assert pensionable_months(date(1956, 9, 20), 2026) == 9

    def test_under_18_all_year_is_zero(self) -> None:
        assert pensionable_months(date(2012, 6, 1), 2026) == 0

    def test_over_70_all_year_is_zero(self) -> None:
        assert pensionable_months(date(1950, 1, 1), 2026) == 0

    def test_turning_70_in_january(self) -> None:
        assert pensionable_months(date(1956, 1, 15), 2026) == 1


# ── draft creation & line storage ─────────────────────────────────────────────


class TestCreateNativeDraft:
    def test_salaried_gross_is_pay_rate(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(pay_rate=Decimal("2500.00")), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        assert run.status == "draft"
        assert run.origin == "native"
        assert run.edition_id == edition.id
        lines = get_lines(run.id, db_path=initialized_db)
        assert len(lines) == 1
        assert lines[0].gross == Decimal("2500.00")
        assert engine.requests[0].gross_pay == Decimal("2500.00")

    def test_hourly_gross_is_rate_times_hours(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        emp = create_employee(
            _employee(pay_type="hourly", pay_rate=Decimal("25.00")), db_path=initialized_db
        )
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            line_inputs={emp.id: LineInput(employee_id=emp.id, hours=Decimal("80"))},
            db_path=initialized_db,
        ).run
        lines = get_lines(run.id, db_path=initialized_db)
        assert lines[0].gross == Decimal("2000.00")

    def test_hourly_without_hours_raises(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(
            _employee(pay_type="hourly", pay_rate=Decimal("25.00")), db_path=initialized_db
        )
        with pytest.raises(MissingHoursError):
            create_native_draft(
                pay_date=date(2026, 1, 15),
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 14),
                pay_period=26,
                db_path=initialized_db,
            )
        # The failed draft rolled back — no run persisted.
        assert list_runs(db_path=initialized_db) == []

    def test_only_matching_frequency_and_active_included(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(employee_number="E1", pay_period=26), db_path=initialized_db)
        create_employee(_employee(employee_number="E2", pay_period=52), db_path=initialized_db)
        create_employee(
            _employee(employee_number="E3", pay_period=26, status="terminated"),
            db_path=initialized_db,
        )
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        lines = get_lines(run.id, db_path=initialized_db)
        assert len(lines) == 1  # only the active, 26-period employee

    def test_missing_edition_raises_before_write(
        self, initialized_db: Path, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        # No edition registered → resolve fails.
        with pytest.raises(NoEditionError):
            create_native_draft(
                pay_date=date(2026, 1, 15),
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 14),
                pay_period=26,
                db_path=initialized_db,
            )
        assert list_runs(db_path=initialized_db) == []

    def test_next_year_pay_date_with_only_current_year_edition_creates_no_run(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)

        with pytest.raises(NoEditionForYearError):
            create_native_draft(
                pay_date=date(2027, 1, 15),
                period_start=date(2027, 1, 1),
                period_end=date(2027, 1, 14),
                pay_period=26,
                db_path=initialized_db,
            )

        assert list_runs(db_path=initialized_db) == []

    def test_cpp_age_out_of_range_is_skipped_and_reported(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        # Born 2012 → under 18 for all of 2026 → PM 0 → skipped, not aborting the run.
        create_employee(
            _employee(employee_number="KID", date_of_birth=date(2012, 6, 1)),
            db_path=initialized_db,
        )
        create_employee(
            _employee(employee_number="ADULT", date_of_birth=date(1990, 6, 1)),
            db_path=initialized_db,
        )
        result = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        # The run still succeeds for the eligible employee.
        lines = get_lines(result.run.id, db_path=initialized_db)
        assert len(lines) == 1
        # The out-of-range employee is reported, not silently dropped.
        assert [e.employee_number for e in result.excluded] == ["KID"]
        assert "18-70" in result.excluded[0].reason

    def test_all_employees_out_of_range_gives_empty_run(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(date_of_birth=date(2012, 6, 1)), db_path=initialized_db)
        result = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        assert get_lines(result.run.id, db_path=initialized_db) == []
        assert len(result.excluded) == 1

    def test_second_draft_replaces_prior(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        first = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        second = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        # The prior draft is replaced: exactly one run remains, and it has the
        # later creation timestamp (the id may be reused by SQLite).
        runs = list_runs(db_path=initialized_db)
        assert len(runs) == 1
        assert second.created_at >= first.created_at


class TestLineStorage:
    def test_income_tax_split_folds_l_and_bonus_into_federal(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        emp = create_employee(_employee(additional_tax=Decimal("25.00")), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            line_inputs={emp.id: LineInput(employee_id=emp.id, bonus=Decimal("1000"))},
            db_path=initialized_db,
        ).run
        line = get_lines(run.id, db_path=initialized_db)[0]
        # total_tax = 100 + 50 + 25(L) = 175; bonus_tax = 20; provincial = 50.
        # federal = total_tax - provincial + bonus_tax = 175 - 50 + 20 = 145.
        assert line.provincial_tax == Decimal("50.00")
        assert line.federal_tax == Decimal("145.00")
        # federal + provincial = total income tax withheld (175 + 20).
        assert line.total_income_tax == Decimal("195.00")

    def test_employer_amounts_stored(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        line = get_lines(run.id, db_path=initialized_db)[0]
        assert line.employer_cpp == Decimal("55.00")  # = employee CPP
        assert line.employer_cpp2 == Decimal("0.00")
        assert line.employer_ei == Decimal("22.40")  # 16.00 x 1.4

    def test_net_reconciles(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(
            _employee(rpp_default=Decimal("30.00"), union_dues_default=Decimal("10.00")),
            db_path=initialized_db,
        )
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        line = get_lines(run.id, db_path=initialized_db)[0]
        # net = gross - (fed+prov+cpp+cpp2+ei) - rpp - union
        # fed+prov = total_tax = 150; withheld statutory = 150+55+0+16 = 221
        expected = Decimal("2500.00") - Decimal("221.00") - Decimal("30.00") - Decimal("10.00")
        assert line.net == expected


# ── YTD ─────────────────────────────────────────────────────────────────────


class TestYtd:
    def test_ytd_carries_prior_finalized_native(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        first = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        finalize_run(first.id, db_path=initialized_db)
        create_native_draft(
            pay_date=date(2026, 1, 29),
            period_start=date(2026, 1, 15),
            period_end=date(2026, 1, 28),
            pay_period=26,
            db_path=initialized_db,
        )
        # The second period's request carries the first period's amounts as YTD.
        second_req = engine.requests[-1]
        assert second_req.ytd_cpp == Decimal("55.00")
        assert second_req.ytd_ei == Decimal("16.00")
        assert second_req.ytd_pensionable == Decimal("2500.00")

    def test_ytd_excludes_unfinalized_draft(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        emp = create_employee(_employee(), db_path=initialized_db)
        # A draft (not finalized) for an earlier date must not count toward YTD.
        create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        totals = ytd_totals(emp.id, 2026, date(2026, 1, 29), db_path=initialized_db)
        assert totals.cpp == Decimal("0")

    def test_ytd_includes_imported(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        emp = create_employee(_employee(), db_path=initialized_db)
        _insert_imported_line(
            initialized_db, employee_id=emp.id, pay_date=date(2026, 1, 8), cpp="40.00", ei="12.00"
        )
        totals = ytd_totals(emp.id, 2026, date(2026, 1, 29), db_path=initialized_db)
        assert totals.cpp == Decimal("40.00")
        assert totals.ei == Decimal("12.00")
        assert totals.pensionable == Decimal("2000.00")

    def test_ytd_attributed_per_employee_across_multiple_prior_runs(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        # P2 regression: the single-pass YTD pre-aggregation must attribute each
        # employee's prior-finalized totals to that employee only, across several
        # prior runs. Two employees with distinct gross; two finalized prior runs.
        create_employee(
            _employee(employee_number="E1", pay_rate=Decimal("2500.00")), db_path=initialized_db
        )
        create_employee(
            _employee(employee_number="E2", pay_rate=Decimal("3000.00")), db_path=initialized_db
        )
        for pay_date, period in (
            (date(2026, 1, 15), (date(2026, 1, 1), date(2026, 1, 14))),
            (date(2026, 1, 29), (date(2026, 1, 15), date(2026, 1, 28))),
        ):
            run = create_native_draft(
                pay_date=pay_date,
                period_start=period[0],
                period_end=period[1],
                pay_period=26,
                db_path=initialized_db,
            ).run
            finalize_run(run.id, db_path=initialized_db)

        # A third draft: its requests carry each employee's own two-run YTD.
        create_native_draft(
            pay_date=date(2026, 2, 12),
            period_start=date(2026, 1, 29),
            period_end=date(2026, 2, 11),
            pay_period=26,
            db_path=initialized_db,
        )
        # Employees build in employee_number order, so the last two requests are
        # E1 then E2. Each stub run contributes cpp 55 / ei 16 and its own gross.
        e1_req, e2_req = engine.requests[-2], engine.requests[-1]
        assert e1_req.gross_pay == Decimal("2500.00")
        assert e1_req.ytd_cpp == Decimal("110.00")  # 2 x 55
        assert e1_req.ytd_ei == Decimal("32.00")  # 2 x 16
        assert e1_req.ytd_pensionable == Decimal("5000.00")  # 2 x 2500
        assert e2_req.gross_pay == Decimal("3000.00")
        assert e2_req.ytd_cpp == Decimal("110.00")
        assert e2_req.ytd_pensionable == Decimal("6000.00")  # 2 x 3000


# ── finalize / idempotency ────────────────────────────────────────────────────


class TestFinalize:
    def test_finalize_locks_run(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        finalized = finalize_run(run.id, db_path=initialized_db)
        assert finalized.status == "finalized"

    def test_finalize_twice_raises(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        finalize_run(run.id, db_path=initialized_db)
        with pytest.raises(RunNotDraftError):
            finalize_run(run.id, db_path=initialized_db)

    def test_duplicate_finalized_native_refused(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        finalize_run(run.id, db_path=initialized_db)
        with pytest.raises(DuplicateFinalizedRunError):
            create_native_draft(
                pay_date=date(2026, 1, 15),
                period_start=date(2026, 1, 1),
                period_end=date(2026, 1, 14),
                pay_period=26,
                db_path=initialized_db,
            )

    def test_finalize_rejects_inconsistent_line(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        # Corrupt a stored net so it no longer reconciles.
        with connect(initialized_db) as conn:
            execute(conn, "UPDATE pay_line SET net = '0.01' WHERE pay_run_id = ?", (run.id,))
        with pytest.raises(InconsistentLineError):
            finalize_run(run.id, db_path=initialized_db)

    def test_finalize_succeeds_with_charitable_donations_default(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        # Regression (R2): a non-zero charitable-donation default must not block
        # finalization. The build subtracts it from net, so the finalize guard must
        # include it in the expected net — otherwise finalize would always raise.
        create_employee(
            _employee(charitable_donations_default=Decimal("15.00")),
            db_path=initialized_db,
        )
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        line = get_lines(run.id, db_path=initialized_db)[0]
        assert line.charitable_donations == Decimal("15.00")
        # net = gross - statutory withheld - charitable
        #     = 2500 - (100+50+55+0+16) - 15 = 2264.00
        expected = Decimal("2500.00") - Decimal("221.00") - Decimal("15.00")
        assert line.net == expected
        # The finalize guard now reconciles including the charitable deduction.
        finalized = finalize_run(run.id, db_path=initialized_db)
        assert finalized.status == "finalized"


# ── reversing adjustment ──────────────────────────────────────────────────────


class TestReversingAdjustment:
    def test_reversal_negates_lines(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        finalize_run(run.id, db_path=initialized_db)
        original = get_lines(run.id, db_path=initialized_db)[0]

        reversal = create_reversing_adjustment(
            run.id, pay_date=date(2026, 1, 16), db_path=initialized_db
        )
        rline = get_lines(reversal.id, db_path=initialized_db)[0]
        assert rline.gross == -original.gross
        assert rline.net == -original.net
        assert rline.cpp == -original.cpp
        assert rline.employer_ei == -original.employer_ei
        # The reversal can itself be finalized (different date, no conflict).
        finalized = finalize_run(reversal.id, db_path=initialized_db)
        assert finalized.status == "finalized"

    def test_reverse_non_finalized_raises(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run  # still a draft
        with pytest.raises(ReversibleRunError):
            create_reversing_adjustment(run.id, db_path=initialized_db)


def test_get_run_none_for_missing(initialized_db: Path) -> None:
    assert get_run(999, db_path=initialized_db) is None


# ── Reason-coded exemptions, HD/F1/Y, no-income-tax wiring ───────────────────


class TestTd1ProfileWiring:
    """The pay-run service feeds the reason-coded exemptions and TD1 inputs into
    the calculation request (and zeroes the tax line for no-income-tax)."""

    def test_full_year_cpp_exemption_zeroes_pensionable(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(cpp_exempt_reason="other"), db_path=initialized_db)
        create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        assert engine.requests[-1].pensionable_earnings == Decimal("0")

    def test_ei_exemption_zeroes_insurable(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(
            _employee(ei_exempt_reason="controlling_shareholder"), db_path=initialized_db
        )
        create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        assert engine.requests[-1].insurable_earnings == Decimal("0")

    def test_hd_f1_and_on_dependants_reach_request(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(
            _employee(
                prescribed_zone_deduction=Decimal("2200.00"),
                authorized_annual_deductions=Decimal("500.00"),
                on_dependants_count=2,
                on_disabled_dependants_count=1,
            ),
            db_path=initialized_db,
        )
        create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        req = engine.requests[-1]
        assert req.prescribed_zone == Decimal("2200.00")
        assert req.annual_deductions == Decimal("500.00")
        assert req.on_dependants_children == 2
        assert req.on_dependants_disabled == 1

    def test_cpt30_midyear_zeroes_after_effective_and_prorates_pm(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(
            _employee(
                cpp_exempt_reason="cpt30_election",
                cpt30_effective_date=date(2026, 6, 1),
            ),
            db_path=initialized_db,
        )
        # A pay date before the effective date contributes at the prorated PM (5).
        create_native_draft(
            pay_date=date(2026, 5, 15),
            period_start=date(2026, 5, 1),
            period_end=date(2026, 5, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        before = engine.requests[-1]
        assert before.pensionable_earnings is None  # contributes (base = gross)
        assert before.cpp_months == 5
        # A pay date on/after the effective date is fully zeroed, same PM.
        create_native_draft(
            pay_date=date(2026, 6, 15),
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 14),
            pay_period=26,
            db_path=initialized_db,
        )
        after = engine.requests[-1]
        assert after.pensionable_earnings == Decimal("0")
        assert after.cpp_months == 5

    def test_no_income_tax_zeroes_tax_line_keeps_cpp_ei(
        self, initialized_db: Path, edition: Edition, engine: _RecordingEngine
    ) -> None:
        create_employee(_employee(no_income_tax=True), db_path=initialized_db)
        run = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 14),
            pay_period=26,
            db_path=initialized_db,
        ).run
        line = get_lines(run.id, db_path=initialized_db)[0]
        assert line.federal_tax == Decimal("0")
        assert line.provincial_tax == Decimal("0")
        # CPP and EI still withheld (the stub returns 55.00 / 16.00).
        assert line.cpp == Decimal("55.00")
        assert line.ei == Decimal("16.00")
        # The income tax the employee keeps raises net: gross - (cpp + ei).
        assert line.net == Decimal("2500.00") - Decimal("55.00") - Decimal("16.00")
