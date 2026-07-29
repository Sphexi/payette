"""pytest-qt tests for taxable benefits on the native pay-run dialog.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.dialogs.pay_run_dialog.PayRunDialog` through its real
widgets: computing a draft, attaching a taxable benefit via the "Benefits…"
action (with the benefit editor stubbed to return a preset list), and recomputing
so the benefit folds into the calculation. The calculation boundary is stubbed to
a deduction that scales with the request's gross (which includes the box-14
benefit), so attaching a benefit demonstrably raises the withholding and lowers
net; the persisted ``pay_benefit`` row is asserted via the DB.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pytest
from PySide6.QtCore import QDate
from PySide6.QtWidgets import QDialog, QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import connect, fetch_all
from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee
from payette.models.benefit import BenefitInput, BenefitType
from payette.services import create_employee, get_lines
from payette.services import payruns as payruns_module
from payette.ui.dialogs import PayRunDialog
from payette.ui.dialogs import pay_run_dialog as pay_run_dialog_module

_CENT = Decimal("0.01")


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


def _scaling_calculate(
    req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
) -> DeductionResponse:
    """A boundary stand-in whose withholding scales with the (benefit-inclusive) base."""
    base = req.gross_pay
    tax = (base * Decimal("0.10")).quantize(_CENT)
    cpp = (base * Decimal("0.05")).quantize(_CENT)
    ei = (base * Decimal("0.02")).quantize(_CENT)
    total = tax + cpp + ei
    return DeductionResponse(
        federal_tax=(tax * Decimal("0.6")).quantize(_CENT),
        provincial_tax=(tax * Decimal("0.4")).quantize(_CENT),
        total_tax=tax,
        cpp_total=cpp,
        cpp_base_portion=cpp,
        cpp2=Decimal("0.00"),
        ei_premium=ei,
        total_deductions=total,
        bonus_tax=None,
        annual_taxable_income=Decimal("0"),
        basic_federal_tax=Decimal("0"),
        annual_federal_tax=Decimal("0"),
        basic_provincial_tax=Decimal("0"),
        annual_provincial_tax=Decimal("0"),
    )


class _StubBenefitDialog:
    """Stand-in for the benefit editor that immediately accepts a preset list."""

    preset: ClassVar[list[BenefitInput]] = []

    def __init__(
        self, parent: object = None, *, benefits: list[BenefitInput] | None = None
    ) -> None:
        self._seed = benefits

    def exec(self) -> int:
        return int(QDialog.DialogCode.Accepted)

    def benefits(self) -> list[BenefitInput]:
        return list(self.preset)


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


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payruns_module, "calculate", _scaling_calculate)

    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _set_dates(dialog: PayRunDialog) -> None:
    dialog.pay_date_edit.setDate(QDate(2026, 1, 15))
    dialog.period_start_edit.setDate(QDate(2026, 1, 1))
    dialog.period_end_edit.setDate(QDate(2026, 1, 14))


def _benefit_rows_for_run(db_path: Path, run_id: int) -> list[dict[str, object]]:
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            "SELECT pb.benefit_type, pb.amount, pb.oi_code, pb.in_box14, pb.pensionable, "
            "pb.insurable FROM pay_benefit pb JOIN pay_line pl ON pb.pay_line_id = pl.id "
            "WHERE pl.pay_run_id = ?",
            (run_id,),
        )
    return [dict(row) for row in rows]


def test_attaching_a_benefit_folds_in_and_persists(
    qtbot: QtBot,
    initialized_db: Path,
    edition: Edition,
    engine: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_employee(_employee(), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    _set_dates(dialog)

    # Baseline: compute with no benefit and record the line's net.
    dialog.compute_button.click()
    baseline_run = dialog._draft_run_id
    assert baseline_run is not None
    net_without_benefit = get_lines(baseline_run, db_path=initialized_db)[0].net
    assert _benefit_rows_for_run(initialized_db, baseline_run) == []

    # Attach a $500 automobile benefit via the "Benefits…" action (editor stubbed).
    _StubBenefitDialog.preset = [
        BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("500.00"))
    ]
    monkeypatch.setattr(pay_run_dialog_module, "BenefitEntryDialog", _StubBenefitDialog)
    dialog.table.setCurrentIndex(dialog._model.index(0, pay_run_dialog_module._COL_NUMBER))

    dialog.benefits_button.click()

    # The benefit is stored on the row and reflected in its summary cell.
    employee_id = int(
        dialog._model.item(0, pay_run_dialog_module._COL_NUMBER).data(
            pay_run_dialog_module._ID_ROLE
        )
    )
    assert dialog._benefits[employee_id][0].amount == Decimal("500.00")
    assert dialog._model.item(0, pay_run_dialog_module._COL_BENEFITS).text() != "—"

    # Attaching a benefit (draft existed) auto-recomputed the draft in place.
    run_with_benefit = dialog._draft_run_id
    assert run_with_benefit is not None
    line = get_lines(run_with_benefit, db_path=initialized_db)[0]

    # Cash gross is unchanged (non-cash benefit) but net dropped: the box-14 benefit
    # raised the tax/CPP/EI base, so more is withheld from the same cash wages.
    assert line.gross == Decimal("2500.00")
    assert line.net < net_without_benefit

    # The pay_benefit row was persisted with its resolved CRA treatment (code 34).
    persisted = _benefit_rows_for_run(initialized_db, run_with_benefit)
    assert len(persisted) == 1
    assert persisted[0]["benefit_type"] == "automobile"
    assert persisted[0]["oi_code"] == 34
    assert Decimal(str(persisted[0]["amount"])) == Decimal("500.00")


def test_no_benefit_selected_row_reports(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    """Clicking Benefits with no row selected reports and does nothing."""
    create_employee(_employee(), db_path=initialized_db)
    dialog = PayRunDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    _set_dates(dialog)
    # No current row selected.
    dialog.table.clearSelection()
    dialog.table.setCurrentIndex(dialog._model.index(-1, -1))

    dialog.benefits_button.click()

    assert dialog._benefits == {}
