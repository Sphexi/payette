"""pytest-qt tests for the native pay-run dialog.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.dialogs.pay_run_dialog.PayRunDialog` through its real
widgets — roster load, hours/bonus entry, Compute Draft, and Finalize — against
the isolated migrated test database, with the calculation boundary stubbed so the
UI test needs no CRA data. Blocking message boxes are patched to no-ops.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtCore import QDate
from PySide6.QtWidgets import QDialog, QMessageBox
from pytestqt.qtbot import QtBot

from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee, LineInput
from payette.models.benefit import BenefitInput, BenefitType
from payette.services import (
    create_employee,
    create_native_draft,
    get_lines,
    get_run,
    list_runs,
)
from payette.services import payruns as payruns_module
from payette.ui.dialogs import PayRunDialog
from payette.ui.dialogs import pay_run_dialog as pay_run_dialog_module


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
    """A fixed deterministic boundary stand-in for UI tests."""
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


@pytest.fixture(autouse=True)
def _quiet_message_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch modal dialogs so nothing blocks the headless run."""
    monkeypatch.setattr(
        pay_run_dialog_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )
    monkeypatch.setattr(
        pay_run_dialog_module.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )
    # Finalize now opens the payment-output prompt. These tests
    # exercise the run/finalize path only, so decline the prompt (no output).
    monkeypatch.setattr(
        pay_run_dialog_module.PaymentPromptDialog,
        "exec",
        lambda self: QDialog.DialogCode.Rejected,
    )


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install the fixed boundary stub for the service the dialog calls."""
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)

    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _set_dates(dialog: PayRunDialog) -> None:
    dialog.pay_date_edit.setDate(QDate(2026, 1, 15))
    dialog.period_start_edit.setDate(QDate(2026, 1, 1))
    dialog.period_end_edit.setDate(QDate(2026, 1, 14))


def test_roster_lists_active_matching_employees(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    create_employee(_employee(employee_number="E1", pay_period=26), db_path=initialized_db)
    create_employee(_employee(employee_number="E2", pay_period=52), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    # Default frequency is bi-weekly (26): only E1 is listed.
    assert dialog._model.rowCount() == 1


def test_compute_then_finalize(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    create_employee(_employee(), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    _set_dates(dialog)

    dialog.compute_button.click()

    # Output columns are populated and finalize is enabled.
    net_item = dialog._model.item(0, pay_run_dialog_module._COL_NET)
    assert net_item.text() != ""
    assert dialog.finalize_button.isEnabled()

    run_id = dialog._draft_run_id
    assert run_id is not None
    assert get_run(run_id, db_path=initialized_db).status == "draft"

    dialog.finalize_button.click()
    assert get_run(run_id, db_path=initialized_db).status == "finalized"


def test_hourly_hours_entry_drives_gross(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    create_employee(_employee(pay_type="hourly", pay_rate=Decimal("25.00")), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    _set_dates(dialog)

    # Enter 80 hours in the (editable) hours cell of the single hourly row.
    dialog._model.item(0, pay_run_dialog_module._COL_HOURS).setText("80")
    dialog.compute_button.click()

    run_id = dialog._draft_run_id
    assert run_id is not None
    line = get_lines(run_id, db_path=initialized_db)[0]
    assert line.gross == Decimal("2000.00")


def test_missing_hours_reports_and_does_not_persist(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    create_employee(_employee(pay_type="hourly", pay_rate=Decimal("25.00")), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    _set_dates(dialog)

    # No hours entered — compute surfaces the error (patched) and persists nothing.
    dialog.compute_button.click()
    assert dialog._draft_run_id is None
    assert list_runs(db_path=initialized_db) == []


# ── frequency default (issue #2) ─────────────────────────────────────────────


def test_default_frequency_is_single_in_use(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    # Only monthly employees exist → the New Pay Run dialog defaults to monthly.
    create_employee(_employee(employee_number="E1", pay_period=12), db_path=initialized_db)
    create_employee(_employee(employee_number="E2", pay_period=12), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    assert dialog._selected_pay_period() == 12
    assert dialog._model.rowCount() == 2


def test_default_frequency_falls_back_to_biweekly_when_mixed(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    # A mix of frequencies (none of them bi-weekly) → default stays bi-weekly (26).
    create_employee(_employee(employee_number="E1", pay_period=12), db_path=initialized_db)
    create_employee(_employee(employee_number="E2", pay_period=52), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    assert dialog._selected_pay_period() == 26
    assert dialog._model.rowCount() == 0  # no bi-weekly employees


# ── reopen an existing draft (issue #1 / #3) ─────────────────────────────────


def test_reopen_draft_restores_inputs_and_finalizes(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    emp = create_employee(
        _employee(pay_type="hourly", pay_rate=Decimal("25.00")), db_path=initialized_db
    ).id
    assert emp is not None
    result = create_native_draft(
        pay_date=date(2026, 1, 15),
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 14),
        pay_period=26,
        line_inputs={
            emp: LineInput(
                employee_id=emp,
                hours=Decimal("80"),
                bonus=Decimal("50.00"),
                benefits=[BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("400"))],
            )
        },
        db_path=initialized_db,
    )
    run_id = result.run.id
    assert run_id is not None

    dialog = PayRunDialog(db_path=initialized_db, pay_run_id=run_id)
    qtbot.addWidget(dialog)

    assert "Edit Pay Run" in dialog.windowTitle()
    # Inputs restored from the stored draft.
    hours_text = dialog._model.item(0, pay_run_dialog_module._COL_HOURS).text()
    assert Decimal(hours_text) == Decimal("80")
    assert dialog._model.item(0, pay_run_dialog_module._COL_BONUS).text() == "50.00"
    assert dialog._benefits == {
        emp: [BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("400"))]
    }
    # Results shown and Finalize enabled without recomputing.
    assert dialog._model.item(0, pay_run_dialog_module._COL_NET).text() != ""
    assert dialog.finalize_button.isEnabled()
    assert dialog._draft_run_id == run_id

    dialog.finalize_button.click()
    assert get_run(run_id, db_path=initialized_db).status == "finalized"


def test_pay_date_in_a_year_with_no_edition_warns_and_blocks_compute(
    qtbot: QtBot, initialized_db: Path, edition: Edition
) -> None:
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)

    dialog.pay_date_edit.setDate(QDate(2027, 1, 15))

    assert dialog.edition_warning.isVisibleTo(dialog)
    assert "2027" in dialog.edition_warning.text()
    assert not dialog.compute_button.isEnabled()


def test_pay_date_moved_back_into_a_covered_year_reenables_compute(
    qtbot: QtBot, initialized_db: Path, edition: Edition
) -> None:
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    dialog.pay_date_edit.setDate(QDate(2027, 1, 15))

    dialog.pay_date_edit.setDate(QDate(2026, 12, 15))

    assert not dialog.edition_warning.isVisibleTo(dialog)
    assert dialog.compute_button.isEnabled()
