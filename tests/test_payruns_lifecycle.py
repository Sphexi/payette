"""Offline tests for the draft/finalized lifecycle service functions.

Covers the additions that let the Pay Runs panel act on a run: ``delete_run``
(discard a native draft), ``get_benefit_inputs`` (repopulate a reopened draft),
and the guarded ``reopen_finalized_run`` / ``check_reopen_finalized`` (unlock a
finalized run back to a draft only when nothing downstream depends on it).

The calculation boundary is stubbed (deterministic, offline) exactly as in
``tests/test_payruns.py`` — these exercise orchestration and the reopen guards,
not the engine's numeric correctness.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute
from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee, Employer, LineInput
from payette.models.benefit import BenefitInput, BenefitType
from payette.services import (
    MONTHLY,
    PayRunNotFoundError,
    PayRunServiceError,
    ReopenBlockedError,
    ReversibleRunError,
    RunNotDraftError,
    check_reopen_finalized,
    create_employee,
    create_native_draft,
    delete_run,
    finalize_run,
    get_benefit_inputs,
    get_lines,
    get_run,
    list_runs,
    period_for_pay_date,
    refresh_remittances,
    reopen_finalized_run,
    save_employer,
    set_remittance_status,
)
from payette.services import payruns as payruns_module


def _employee(**overrides: object) -> Employee:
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


def _stub_calculate(
    req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
) -> DeductionResponse:
    """A fixed deterministic boundary stand-in (net reconciles by construction)."""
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


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)
    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _make_draft(db_path: Path, *, pay_date: date, employee_id: int | None = None) -> int:
    """Create (or replace) a native draft for ``pay_date`` and return its run id."""
    if employee_id is None:
        employee_id = create_employee(_employee(), db_path=db_path).id
    result = create_native_draft(
        pay_date=pay_date,
        period_start=pay_date,
        period_end=pay_date,
        pay_period=26,
        db_path=db_path,
    )
    assert result.run.id is not None
    return result.run.id


def _make_finalized(db_path: Path, *, pay_date: date, employee_id: int | None = None) -> int:
    run_id = _make_draft(db_path, pay_date=pay_date, employee_id=employee_id)
    finalize_run(run_id, db_path=db_path)
    return run_id


# ── delete_run ────────────────────────────────────────────────────────────────


class TestDeleteRun:
    def test_removes_draft_and_lines(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        run_id = _make_draft(initialized_db, pay_date=date(2026, 1, 15))
        assert get_lines(run_id, db_path=initialized_db)  # a line exists

        delete_run(run_id, db_path=initialized_db)

        assert get_run(run_id, db_path=initialized_db) is None
        assert get_lines(run_id, db_path=initialized_db) == []
        assert list_runs(db_path=initialized_db) == []

    def test_refuses_finalized(self, initialized_db: Path, edition: Edition, engine: None) -> None:
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 1, 15))
        with pytest.raises(RunNotDraftError):
            delete_run(run_id, db_path=initialized_db)
        assert get_run(run_id, db_path=initialized_db) is not None  # still there

    def test_missing_run_raises(self, initialized_db: Path) -> None:
        with pytest.raises(PayRunNotFoundError):
            delete_run(9999, db_path=initialized_db)

    def test_refuses_imported(self, initialized_db: Path) -> None:
        with connect(initialized_db) as conn:
            conn.execute("BEGIN")
            batch = execute(
                conn,
                "INSERT INTO import_batch (source, tax_year, imported_at, row_count) "
                "VALUES ('csv', 2026, '2026-01-01T00:00:00+00:00', 0)",
            )
            run = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, import_batch_id, "
                " status, created_at) "
                "VALUES ('2026-01-15', '2026-01-15', '2026-01-15', 26, 'imported', ?, "
                " 'draft', '2026-01-01T00:00:00+00:00')",
                (batch.lastrowid,),
            )
            conn.execute("COMMIT")
        with pytest.raises(PayRunServiceError):
            delete_run(int(run.lastrowid), db_path=initialized_db)


# ── get_benefit_inputs ──────────────────────────────────────────────────────────


class TestGetBenefitInputs:
    def test_reconstructs_entered_benefits(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        emp = create_employee(_employee(), db_path=initialized_db).id
        assert emp is not None
        result = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 15),
            pay_period=26,
            line_inputs={
                emp: LineInput(
                    employee_id=emp,
                    benefits=[
                        BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("400.00"))
                    ],
                )
            },
            db_path=initialized_db,
        )
        assert result.run.id is not None

        benefits = get_benefit_inputs(result.run.id, db_path=initialized_db)
        assert list(benefits) == [emp]
        assert benefits[emp] == [
            BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("400.00"))
        ]

    def test_no_benefits_is_empty(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        run_id = _make_draft(initialized_db, pay_date=date(2026, 1, 15))
        assert get_benefit_inputs(run_id, db_path=initialized_db) == {}


# ── reopen_finalized_run / check_reopen_finalized ────────────────────────────────


class TestReopenFinalizedRun:
    def test_unlocks_latest_finalized_to_draft(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 6, 15))

        check = check_reopen_finalized(run_id, db_path=initialized_db)
        assert check.can_reopen
        assert check.blocked == ()

        reopened = reopen_finalized_run(run_id, db_path=initialized_db)
        assert reopened.status == "draft"
        assert get_run(run_id, db_path=initialized_db).status == "draft"

    def test_blocked_by_later_finalized_run(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        emp = create_employee(_employee(), db_path=initialized_db).id
        january = _make_finalized(initialized_db, pay_date=date(2026, 1, 15), employee_id=emp)
        _make_finalized(initialized_db, pay_date=date(2026, 2, 15), employee_id=emp)

        check = check_reopen_finalized(january, db_path=initialized_db)
        assert not check.can_reopen
        assert any("later finalized" in reason for reason in check.blocked)
        with pytest.raises(ReopenBlockedError):
            reopen_finalized_run(january, db_path=initialized_db)
        # A later run in a *different* year does not block.
        assert get_run(january, db_path=initialized_db).status == "finalized"

    def test_blocked_by_generated_t4_slips(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        emp = create_employee(_employee(), db_path=initialized_db).id
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 3, 15), employee_id=emp)
        with connect(initialized_db) as conn:
            conn.execute("BEGIN")
            execute(
                conn,
                "INSERT INTO t4_slip (tax_year, employee_id, province_of_employment) "
                "VALUES (2026, ?, 'ON')",
                (emp,),
            )
            conn.execute("COMMIT")

        check = check_reopen_finalized(run_id, db_path=initialized_db)
        assert any("T4 slips" in reason for reason in check.blocked)
        with pytest.raises(ReopenBlockedError):
            reopen_finalized_run(run_id, db_path=initialized_db)

    def test_blocked_by_remitted_remittance(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        save_employer(
            Employer(legal_name="Acme Co", remitter_type="monthly"), db_path=initialized_db
        )
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 4, 15))

        refresh_remittances(2026, MONTHLY, db_path=initialized_db)
        label = period_for_pay_date(date(2026, 4, 15), MONTHLY).label
        set_remittance_status(2026, label, "remitted", db_path=initialized_db)

        check = check_reopen_finalized(run_id, db_path=initialized_db)
        assert any("remitted" in reason for reason in check.blocked)
        with pytest.raises(ReopenBlockedError):
            reopen_finalized_run(run_id, db_path=initialized_db)

    def test_pending_remittance_does_not_block(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        save_employer(
            Employer(legal_name="Acme Co", remitter_type="monthly"), db_path=initialized_db
        )
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 5, 15))

        # The period exists but is still pending — precise mapping means no block.
        refresh_remittances(2026, MONTHLY, db_path=initialized_db)

        check = check_reopen_finalized(run_id, db_path=initialized_db)
        assert check.can_reopen
        reopen_finalized_run(run_id, db_path=initialized_db)
        assert get_run(run_id, db_path=initialized_db).status == "draft"

    def test_payment_artifact_is_soft_warning_only(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 7, 15))
        with connect(initialized_db) as conn:
            conn.execute("BEGIN")
            execute(
                conn,
                "INSERT INTO eft_assignment (pay_run_id, file_creation_number, format_key, "
                " assigned_at) VALUES (?, 1, 'cpa005', '2026-01-01T00:00:00+00:00')",
                (run_id,),
            )
            conn.execute("COMMIT")

        check = check_reopen_finalized(run_id, db_path=initialized_db)
        assert check.can_reopen  # a produced payment file warns but does not block
        assert any("EFT" in warning for warning in check.warnings)
        reopen_finalized_run(run_id, db_path=initialized_db)
        assert get_run(run_id, db_path=initialized_db).status == "draft"

    def test_issued_roe_is_soft_warning_only(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        emp = create_employee(_employee(), db_path=initialized_db).id
        run_id = _make_finalized(initialized_db, pay_date=date(2026, 7, 15), employee_id=emp)
        with connect(initialized_db) as conn:
            conn.execute("BEGIN")
            execute(
                conn,
                "INSERT INTO roe (employee_id, last_day_paid, status) "
                "VALUES (?, '2026-07-31', 'finalized')",
                (emp,),
            )
            conn.execute("COMMIT")

        check = check_reopen_finalized(run_id, db_path=initialized_db)
        assert check.can_reopen  # an issued ROE warns but does not block
        assert any("Record of Employment" in warning for warning in check.warnings)
        reopen_finalized_run(run_id, db_path=initialized_db)
        assert get_run(run_id, db_path=initialized_db).status == "draft"

    def test_reopen_requires_finalized_native_run(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        draft = _make_draft(initialized_db, pay_date=date(2026, 8, 15))
        with pytest.raises(ReversibleRunError):
            reopen_finalized_run(draft, db_path=initialized_db)
        with pytest.raises(ReversibleRunError):
            check_reopen_finalized(draft, db_path=initialized_db)

    def test_check_missing_run_raises(self, initialized_db: Path) -> None:
        with pytest.raises(PayRunNotFoundError):
            check_reopen_finalized(9999, db_path=initialized_db)
