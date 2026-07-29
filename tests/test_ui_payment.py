"""pytest-qt tests for the payment output UI.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Covers the finalize-time :class:`PaymentPromptDialog` (pre-fill from the payment
default and the normalised selection) and the pay-run dialog's finalize →
prompt → save → worker-thread generate flow, plus the employer-side summary
panel. Blocking dialogs (message boxes, save dialog) are patched to no-ops.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pypdf
import pytest
from PySide6.QtCore import QDate
from PySide6.QtWidgets import QDialog, QMessageBox
from pytestqt.qtbot import QtBot

from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee
from payette.models.employer import Employer
from payette.services import create_employee, load_app_settings, save_employer
from payette.services import payruns as payruns_module
from payette.ui.dialogs import PaymentPromptDialog, PayRunDialog
from payette.ui.dialogs import pay_run_dialog as pay_run_dialog_module

# ── PaymentPromptDialog ───────────────────────────────────────────────────────


class TestPaymentPromptDialog:
    def test_prefill_cheque_default(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("cheque")
        qtbot.addWidget(dialog)
        assert dialog.paystubs_check.isChecked()
        assert dialog.cheque_register_check.isChecked()
        # EFT is selectable but not pre-checked by the cheque default.
        assert dialog.eft_check.isEnabled()
        assert not dialog.eft_check.isChecked()

    def test_prefill_none_default(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("none")
        qtbot.addWidget(dialog)
        assert not dialog.paystubs_check.isChecked()
        assert not dialog.cheque_register_check.isChecked()

    def test_prefill_ask_default(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("ask")
        qtbot.addWidget(dialog)
        assert dialog.paystubs_check.isChecked()
        assert not dialog.cheque_register_check.isChecked()

    def test_printable_cheques_disabled_until_register(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("ask")
        qtbot.addWidget(dialog)
        assert not dialog.printable_cheques_check.isEnabled()
        dialog.cheque_register_check.setChecked(True)
        assert dialog.printable_cheques_check.isEnabled()

    def test_printable_implies_register(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("cheque")
        qtbot.addWidget(dialog)
        dialog.cheque_register_check.setChecked(True)
        dialog.printable_cheques_check.setChecked(True)
        selection = dialog.selection()
        assert selection.printable_cheques
        assert selection.cheque_register

    def test_prefill_eft_default(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("eft")
        qtbot.addWidget(dialog)
        assert dialog.eft_check.isChecked()
        assert dialog.selection().eft is True
        # The EFT default does not pre-check the cheque register.
        assert not dialog.cheque_register_check.isChecked()

    def test_prefill_both_default_checks_cheque_and_eft(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("both")
        qtbot.addWidget(dialog)
        assert dialog.cheque_register_check.isChecked()
        assert dialog.eft_check.isChecked()

    def test_eft_selectable_and_reported(self, qtbot: QtBot) -> None:
        dialog = PaymentPromptDialog("ask")
        qtbot.addWidget(dialog)
        assert not dialog.selection().eft
        dialog.eft_check.setChecked(True)
        assert dialog.selection().eft is True


# ── Pay-run dialog payment flow ───────────────────────────────────────────────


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


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)

    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


@pytest.fixture(autouse=True)
def _quiet_message_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch modal message boxes so nothing blocks the headless run."""
    for name in ("information", "warning"):
        monkeypatch.setattr(
            pay_run_dialog_module.QMessageBox,
            name,
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
        )
    # Default: decline the "open the file now?" question.
    monkeypatch.setattr(
        pay_run_dialog_module.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )


def _set_dates(dialog: PayRunDialog) -> None:
    dialog.pay_date_edit.setDate(QDate(2026, 1, 15))
    dialog.period_start_edit.setDate(QDate(2026, 1, 1))
    dialog.period_end_edit.setDate(QDate(2026, 1, 14))


class TestPayRunPaymentFlow:
    def test_summary_shows_employer_side_after_compute(
        self, qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
    ) -> None:
        create_employee(_employee(), db_path=initialized_db)
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _set_dates(dialog)
        dialog.compute_button.click()

        summary = dialog.summary_label.text()
        assert "Employer side" in summary
        assert "Employer CPP" in summary
        # Employer EI = 16 * 1.4 = 22.40 for the single employee.
        assert "22.40" in summary

    def test_finalize_declined_prompt_generates_nothing(
        self,
        qtbot: QtBot,
        initialized_db: Path,
        edition: Edition,
        engine: None,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        save_employer(Employer(legal_name="Acme Corp"), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _set_dates(dialog)
        dialog.compute_button.click()

        # Reject the payment prompt.
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "exec",
            lambda self: QDialog.DialogCode.Rejected,
        )
        dialog.finalize_button.click()
        assert dialog._finalized_run_id is not None
        # Compute/finalize both locked after finalize.
        assert not dialog.compute_button.isEnabled()
        assert not dialog.finalize_button.isEnabled()

    def test_finalize_generates_paystubs(
        self,
        qtbot: QtBot,
        initialized_db: Path,
        edition: Edition,
        engine: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        save_employer(Employer(legal_name="Acme Corp"), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _set_dates(dialog)
        dialog.compute_button.click()

        stub_path = tmp_path / "stubs.pdf"
        # Accept the prompt and select paystubs only.
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "exec",
            lambda self: QDialog.DialogCode.Accepted,
        )
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "selection",
            lambda self: _paystub_only_selection(),
        )
        monkeypatch.setattr(
            pay_run_dialog_module.QFileDialog,
            "getSaveFileName",
            staticmethod(lambda *a, **k: (str(stub_path), "PDF files (*.pdf)")),
        )

        dialog.finalize_button.click()
        # The generation runs on a worker thread; wait until it drains.
        qtbot.waitUntil(lambda: not dialog._active_workers, timeout=5000)

        assert stub_path.exists()
        assert len(pypdf.PdfReader(str(stub_path)).pages) == 1

    def test_finalize_generates_cheque_register(
        self,
        qtbot: QtBot,
        initialized_db: Path,
        edition: Edition,
        engine: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        save_employer(Employer(legal_name="Acme Corp"), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _set_dates(dialog)
        dialog.compute_button.click()

        reg_path = tmp_path / "reg.pdf"
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "exec",
            lambda self: QDialog.DialogCode.Accepted,
        )
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "selection",
            lambda self: _cheque_only_selection(),
        )
        monkeypatch.setattr(
            pay_run_dialog_module.QFileDialog,
            "getSaveFileName",
            staticmethod(lambda *a, **k: (str(reg_path), "PDF files (*.pdf)")),
        )

        dialog.finalize_button.click()
        qtbot.waitUntil(lambda: not dialog._active_workers, timeout=5000)

        assert reg_path.exists()
        # The cheque counter advanced by one.
        assert load_app_settings(db_path=initialized_db).next_cheque_number == 2

    def test_finalize_generates_eft_file(
        self,
        qtbot: QtBot,
        initialized_db: Path,
        edition: Edition,
        engine: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(_eft_employee(), db_path=initialized_db)
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _set_dates(dialog)
        dialog.compute_button.click()

        eft_path = tmp_path / "eft.txt"
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "exec",
            lambda self: QDialog.DialogCode.Accepted,
        )
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "selection",
            lambda self: _eft_only_selection(),
        )
        monkeypatch.setattr(
            pay_run_dialog_module.QFileDialog,
            "getSaveFileName",
            staticmethod(lambda *a, **k: (str(eft_path), "EFT files (*.txt)")),
        )

        dialog.finalize_button.click()
        qtbot.waitUntil(lambda: not dialog._active_workers, timeout=5000)

        assert eft_path.exists()
        lines = eft_path.read_bytes().split(b"\r\n")
        # A header, one credit record, and a trailer (plus a trailing empty split).
        records = [line for line in lines if line]
        assert len(records) == 3
        assert all(len(record) == 1464 for record in records)
        assert records[0][:1] == b"A"
        assert records[1][:1] == b"C"
        assert records[2][:1] == b"Z"

    def test_cancel_cheque_save_still_generates_eft(
        self,
        qtbot: QtBot,
        initialized_db: Path,
        edition: Edition,
        engine: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Cheque register + EFT both selected, but the cheque save dialog is
        # cancelled. The EFT file must still be produced — each artifact's
        # cancellation is independent.
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(_eft_employee(), db_path=initialized_db)
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _set_dates(dialog)
        dialog.compute_button.click()

        eft_path = tmp_path / "eft.txt"
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "exec",
            lambda self: QDialog.DialogCode.Accepted,
        )
        monkeypatch.setattr(
            pay_run_dialog_module.PaymentPromptDialog,
            "selection",
            lambda self: _cheque_and_eft_selection(),
        )

        def _save(*args: object, **kwargs: object) -> tuple[str, str]:
            caption = args[1] if len(args) > 1 else ""
            if caption == "Save EFT file":
                return (str(eft_path), "EFT files (*.txt)")
            return ("", "")  # cancel the cheque-register save

        monkeypatch.setattr(
            pay_run_dialog_module.QFileDialog, "getSaveFileName", staticmethod(_save)
        )

        dialog.finalize_button.click()
        qtbot.waitUntil(lambda: not dialog._active_workers, timeout=5000)

        assert eft_path.exists()  # EFT was not abandoned by the cheque cancel
        # The cheque counter never advanced (its generation was skipped).
        assert load_app_settings(db_path=initialized_db).next_cheque_number == 1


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


def _eft_employee() -> Employee:
    return _employee(
        payment_method="eft",
        bank_institution="003",
        bank_transit="12345",
        bank_account="987654321",
    )


def _eft_only_selection() -> object:
    from payette.ui.dialogs import PaymentSelection

    return PaymentSelection(
        paystubs=False, cheque_register=False, printable_cheques=False, eft=True
    )


def _paystub_only_selection() -> object:
    from payette.ui.dialogs import PaymentSelection

    return PaymentSelection(
        paystubs=True, cheque_register=False, printable_cheques=False, eft=False
    )


def _cheque_and_eft_selection() -> object:
    from payette.ui.dialogs import PaymentSelection

    return PaymentSelection(paystubs=False, cheque_register=True, printable_cheques=False, eft=True)


def _cheque_only_selection() -> object:
    from payette.ui.dialogs import PaymentSelection

    return PaymentSelection(
        paystubs=False, cheque_register=True, printable_cheques=False, eft=False
    )
