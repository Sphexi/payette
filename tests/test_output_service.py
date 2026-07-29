"""Integration tests for the payment-output service (§9).

Builds real finalized native runs (through the pay-run service, with the
calculation boundary stubbed) and exercises paystub/cheque assembly and
generation end-to-end: YTD accumulation, cheque-number assignment and the
settings counter advance, employer-side totals, and the imported-run and
employer-profile guards.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pypdf
import pytest

from payette.db import connect, execute
from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee
from payette.models.employer import Employer
from payette.services import (
    NoEmployerProfileError,
    NoOutputLinesError,
    NotNativeRunError,
    RunNotFinalizedError,
    assemble_paystubs,
    create_native_draft,
    finalize_run,
    generate_cheque_register,
    generate_paystubs,
    load_app_settings,
    run_totals,
    save_app_settings,
    save_employer,
    ytd_line_totals,
)
from payette.services import payruns as payruns_module


def _stub_calculate(
    req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
) -> DeductionResponse:
    """Fixed per-period amounts so storage/YTD/employer figures assert exactly."""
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
        "payment_method": "cheque",
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


def _employer() -> Employer:
    return Employer(
        legal_name="Acme Holdings Ltd.",
        operating_name="Acme Corp",
        address_line1="123 Main St",
        city="Toronto",
        province="ON",
        postal_code="M1A 1A1",
    )


def _create_and_finalize(db_path: Path, *, pay_date: date = date(2026, 1, 15)) -> int:
    """Compute and finalize a native run for the configured roster; return its id."""
    result = create_native_draft(
        pay_date=pay_date,
        period_start=pay_date,
        period_end=pay_date,
        pay_period=26,
        db_path=db_path,
    )
    finalize_run(result.run.id, db_path=db_path)  # type: ignore[arg-type]
    assert result.run.id is not None
    return result.run.id


# ── paystub assembly & generation ─────────────────────────────────────────────


class TestPaystubGeneration:
    def test_generates_pdf_per_employee(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(_employee(employee_number="E1"), db_path=initialized_db)
        create_employee(_employee(employee_number="E2"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        out = generate_paystubs(run_id, tmp_path / "stubs.pdf", db_path=initialized_db)
        reader = pypdf.PdfReader(str(out))
        assert len(reader.pages) == 2
        assert "Acme Corp" in reader.pages[0].extract_text()

    def test_requires_employer_profile(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)
        with pytest.raises(NoEmployerProfileError):
            generate_paystubs(run_id, tmp_path / "stubs.pdf", db_path=initialized_db)

    def test_rejects_draft_run(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        # Output pins a finalized-only YTD; a draft run would exclude its own
        # not-yet-finalized line and understate YTD, so output is gated on
        # finalization.
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        draft = create_native_draft(
            pay_date=date(2026, 1, 15),
            period_start=date(2026, 1, 15),
            period_end=date(2026, 1, 15),
            pay_period=26,
            db_path=initialized_db,
        )
        assert draft.run.id is not None
        with pytest.raises(RunNotFinalizedError):
            assemble_paystubs(draft.run.id, db_path=initialized_db)

    def test_ytd_accumulates_across_finalized_runs(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        emp = create_employee(_employee(), db_path=initialized_db)
        assert emp.id is not None
        _create_and_finalize(initialized_db, pay_date=date(2026, 1, 15))
        _create_and_finalize(initialized_db, pay_date=date(2026, 1, 29))

        # YTD through the second pay date includes both finalized lines.
        ytd = ytd_line_totals(emp.id, 2026, date(2026, 1, 29), db_path=initialized_db)
        assert ytd.gross == Decimal("5000.00")
        assert ytd.cpp == Decimal("110.00")

        stubs = assemble_paystubs(
            _second_run_id(initialized_db), show_ytd=True, db_path=initialized_db
        )
        assert stubs[0].ytd is not None
        assert stubs[0].ytd.gross == Decimal("5000.00")
        assert stubs[0].current.gross == Decimal("2500.00")

    def test_show_ytd_override_none_uses_settings(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        settings = load_app_settings(db_path=initialized_db)
        save_app_settings(
            settings.model_copy(update={"paystub_show_ytd": False}), db_path=initialized_db
        )
        stubs = assemble_paystubs(run_id, db_path=initialized_db)
        assert stubs[0].ytd is None


def _second_run_id(db_path: Path) -> int:
    """Return the most recent finalized native run id (the second run above)."""
    from payette.services import list_runs

    runs = [r for r in list_runs(db_path=db_path) if r.origin == "native"]
    assert runs and runs[0].id is not None
    return runs[0].id


# ── cheque register & numbering ───────────────────────────────────────────────


class TestChequeRegisterGeneration:
    def test_numbers_from_settings_and_advances_counter(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        start = load_app_settings(db_path=initialized_db)
        save_app_settings(
            start.model_copy(update={"next_cheque_number": 500}), db_path=initialized_db
        )

        create_employee(_employee(employee_number="E1"), db_path=initialized_db)
        create_employee(_employee(employee_number="E2"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        result = generate_cheque_register(run_id, tmp_path / "reg.pdf", db_path=initialized_db)
        assert result.count == 2
        assert result.first_cheque_number == 500
        assert result.last_cheque_number == 501
        assert result.total == Decimal("4558.00")  # 2 * (2500 - 221)
        assert result.cheques_path is None

        # The running sequence advanced by the number of cheques written.
        assert load_app_settings(db_path=initialized_db).next_cheque_number == 502

    def test_regeneration_reuses_numbers_and_does_not_advance_counter(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        """G2 #1: regenerating a run's register reuses its assigned cheque numbers
        and leaves the running counter untouched — a re-print must not burn numbers.
        """
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        start = load_app_settings(db_path=initialized_db)
        save_app_settings(
            start.model_copy(update={"next_cheque_number": 500}), db_path=initialized_db
        )
        create_employee(_employee(employee_number="E1"), db_path=initialized_db)
        create_employee(_employee(employee_number="E2"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        first = generate_cheque_register(run_id, tmp_path / "reg.pdf", db_path=initialized_db)
        assert first.first_cheque_number == 500
        assert first.last_cheque_number == 501
        assert load_app_settings(db_path=initialized_db).next_cheque_number == 502

        # Regenerate the same run: identical numbers, and the counter does not move.
        again = generate_cheque_register(run_id, tmp_path / "reg2.pdf", db_path=initialized_db)
        assert again.first_cheque_number == 500
        assert again.last_cheque_number == 501
        assert load_app_settings(db_path=initialized_db).next_cheque_number == 502

    def test_only_cheque_method_positive_net(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(
            _employee(employee_number="E1", payment_method="cheque"), db_path=initialized_db
        )
        create_employee(
            _employee(employee_number="E2", payment_method="eft"), db_path=initialized_db
        )
        run_id = _create_and_finalize(initialized_db)

        result = generate_cheque_register(run_id, tmp_path / "reg.pdf", db_path=initialized_db)
        # Only the cheque-method employee gets a cheque.
        assert result.count == 1

    def test_no_cheque_employees_raises(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(_employee(payment_method="eft"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)
        with pytest.raises(NoOutputLinesError):
            generate_cheque_register(run_id, tmp_path / "reg.pdf", db_path=initialized_db)
        # A failed generation must not advance the cheque counter.
        assert load_app_settings(db_path=initialized_db).next_cheque_number == 1

    def test_include_cheques_writes_second_file(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        result = generate_cheque_register(
            run_id,
            tmp_path / "reg.pdf",
            include_cheques=True,
            cheques_path=tmp_path / "chq.pdf",
            db_path=initialized_db,
        )
        assert result.cheques_path is not None
        assert result.cheques_path.exists()

    def test_include_cheques_requires_path(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        from payette.services import create_employee

        save_employer(_employer(), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)
        with pytest.raises(ValueError, match="cheques_path"):
            generate_cheque_register(
                run_id, tmp_path / "reg.pdf", include_cheques=True, db_path=initialized_db
            )


# ── run totals (employer side) ────────────────────────────────────────────────


class TestRunTotals:
    def test_employer_side_totals(
        self, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        from payette.services import create_employee

        create_employee(_employee(employee_number="E1"), db_path=initialized_db)
        create_employee(_employee(employee_number="E2"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        totals = run_totals(run_id, db_path=initialized_db)
        assert totals.cpp == Decimal("110.00")
        assert totals.ei == Decimal("32.00")
        assert totals.employer_cpp == Decimal("110.00")  # matches employee CPP
        assert totals.employer_ei == Decimal("44.80")  # 2 * (16 * 1.4)
        assert totals.income_tax == Decimal("300.00")  # 2 * 150


# ── Guard: imported runs produce no output ────────────────────────────────────


class TestImportedRunGuard:
    def test_imported_run_refused(self, initialized_db: Path, tmp_path: Path) -> None:
        with connect(initialized_db) as conn:
            conn.execute("BEGIN")
            batch = execute(
                conn,
                "INSERT INTO import_batch (source, tax_year, imported_at, row_count) "
                "VALUES ('csv', 2026, '2026-01-01T00:00:00+00:00', 1)",
            )
            run = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, import_batch_id, "
                " status, created_at) "
                "VALUES ('2026-01-15', '2026-01-01', '2026-01-15', 26, 'imported', ?, "
                " 'finalized', '2026-01-01T00:00:00+00:00')",
                (batch.lastrowid,),
            )
            conn.execute("COMMIT")
            run_id = run.lastrowid
        assert run_id is not None
        save_employer(_employer(), db_path=initialized_db)
        with pytest.raises(NotNativeRunError):
            generate_paystubs(run_id, tmp_path / "stubs.pdf", db_path=initialized_db)
