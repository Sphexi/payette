"""Tests for the retrospective payment register (B3; S31 G2 #1 follow-on).

Drives the full generate chain — a finalized native run through
:func:`generate_cheque_register` / :func:`generate_eft` (calculation boundary
stubbed) — so the persisted ``cheque_assignment`` / ``eft_assignment`` rows exist,
then reconstructs the payment register from them and asserts every figure exactly
in :class:`~decimal.Decimal`. A qtbot test opens the dialog against the generated
database (headless via ``QT_QPA_PLATFORM=offscreen``).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee
from payette.models.employer import Employer
from payette.services import (
    create_employee,
    create_native_draft,
    finalize_run,
    generate_cheque_register,
    generate_eft,
    list_employees,
    payment_register,
    save_employer,
    update_employee,
)
from payette.services import payruns as payruns_module
from payette.services.reporting import PAYMENT_METHOD_CHEQUE, PAYMENT_METHOD_EFT
from payette.ui.views.reports import PaymentRegisterReportDialog

# Stubbed per-line deductions: gross 2500 - (100+50+55+0+16) = 2279.00 net.
_NET = Decimal("2279.00")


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


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)
    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _employee(number: str, method: str) -> Employee:
    return Employee(
        employee_number=number,
        first_name="Pat",
        last_name=number,
        sin="046454286",
        date_of_birth=date(1990, 3, 4),
        province_of_employment="ON",
        pay_period=26,
        pay_rate=Decimal("2500.00"),
        pay_type="salary",
        td1_federal_claim_code=1,
        td1_provincial_claim_code=1,
        payment_method=method,
        bank_institution="003",
        bank_transit="12345",
        bank_account="987654321",
    )


def _eft_employer() -> Employer:
    return Employer(
        legal_name="Acme Holdings Ltd.",
        operating_name="Acme Corp",
        eft_originator_id="0123456789",
        eft_settlement_institution="004",
        eft_settlement_transit="10202",
        eft_settlement_account="1234567",
        eft_originator_short_name="ACME",
        eft_originator_long_name="Acme Holdings Ltd.",
    )


def _seed_run(db_path: Path, *, pay_date: date = date(2026, 1, 15)) -> int:
    """Create + finalize a native run covering all employees, return its id."""
    result = create_native_draft(
        pay_date=pay_date,
        period_start=pay_date,
        period_end=pay_date,
        pay_period=26,
        db_path=db_path,
    )
    assert result.run.id is not None
    finalize_run(result.run.id, db_path=db_path)
    return result.run.id


def _generate_all(db_path: Path, run_id: int, tmp_path: Path) -> None:
    """Generate the cheque register and the EFT file so assignments are persisted."""
    generate_cheque_register(run_id, tmp_path / "register.pdf", db_path=db_path)
    generate_eft(run_id, tmp_path / "eft.txt", db_path=db_path)


@pytest.fixture
def generated_db(initialized_db: Path, edition: Edition, engine: None, tmp_path: Path) -> Path:
    """A DB with two cheque employees + one EFT employee, both artifacts generated."""
    save_employer(_eft_employer(), db_path=initialized_db)
    create_employee(_employee("E1", "cheque"), db_path=initialized_db)
    create_employee(_employee("E2", "cheque"), db_path=initialized_db)
    create_employee(_employee("E3", "eft"), db_path=initialized_db)
    run_id = _seed_run(initialized_db)
    _generate_all(initialized_db, run_id, tmp_path)
    return initialized_db


def test_payment_register_lists_cheques_and_eft(generated_db: Path) -> None:
    report = payment_register(tax_year=2026, db_path=generated_db)

    # Two cheque payments (numbers 1, 2 in employee-number order) + one EFT credit.
    assert report.cheque_count == 2
    assert report.eft_count == 1
    assert report.reconstruction_exact is True
    assert report.cheque_total == Decimal("4558.00")  # 2 x 2279.00
    assert report.eft_total == _NET
    assert report.total == Decimal("6837.00")

    cheques = [r for r in report.rows if r.method == PAYMENT_METHOD_CHEQUE]
    assert [r.reference for r in cheques] == ["1", "2"]
    assert [r.employee_number for r in cheques] == ["E1", "E2"]
    assert all(r.amount == _NET for r in cheques)

    eft = [r for r in report.rows if r.method == PAYMENT_METHOD_EFT]
    assert len(eft) == 1
    assert eft[0].reference == "EFT #0001"  # employer's first file-creation number
    assert eft[0].employee_number == "E3"
    assert eft[0].amount == _NET


def test_payment_register_year_filter_excludes_other_years(generated_db: Path) -> None:
    # The seeded run is paid in 2026; a 2025 query returns nothing.
    assert payment_register(tax_year=2025, db_path=generated_db).rows == []


def test_payment_register_flags_inexact_reconstruction(generated_db: Path) -> None:
    # After the cheques were issued, one cheque employee's method changes to EFT.
    # The stored cheque_assignment still says 2 cheques, but only one cheque-method
    # line can now be re-derived — the register must flag the drift, not assert a
    # wrong number.
    employees = {e.employee_number: e for e in list_employees(db_path=generated_db)}
    e2 = employees["E2"]
    assert e2.id is not None
    update_employee(e2.model_copy(update={"payment_method": "eft"}), db_path=generated_db)

    report = payment_register(tax_year=2026, db_path=generated_db)
    assert report.reconstruction_exact is False


def test_payment_register_dialog_populates(generated_db: Path, qtbot: QtBot) -> None:
    view = PaymentRegisterReportDialog(db_path=generated_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(2026)
    # Three payments (2 cheque + 1 EFT) plus the grand-total row.
    assert view._model.rowCount() == 4
