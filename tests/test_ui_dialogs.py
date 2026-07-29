"""pytest-qt tests for the employer/employee/settings dialogs and the employee list view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives the employer, employee, and settings dialogs through their real widgets
and Save/Cancel button box — field entry, validation-error reporting, and
persistence — plus the employee list view's load/refresh.

The dialogs and view are given ``db_path=initialized_db`` so their service calls
hit the isolated, migrated test database.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog, QDialogButtonBox
from pytestqt.qtbot import QtBot

from payette.models import Employee, Employer
from payette.services import (
    create_employee,
    get_employee,
    get_employer,
    load_app_settings,
    save_employer,
)
from payette.ui.dialogs import EmployeeDialog, EmployerDialog, SettingsDialog
from payette.ui.dialogs import employee_dialog as employee_dialog_module
from payette.ui.dialogs import employer_dialog as employer_dialog_module
from payette.ui.dialogs import settings_dialog as settings_dialog_module
from payette.ui.views import EmployeeListDialog


def _click_save(dialog: QDialog) -> None:
    """Click a dialog's Save button, exercising the real accepted signal path."""
    button = dialog._buttons.button(QDialogButtonBox.StandardButton.Save)
    button.click()


def _make_employee(**overrides: object) -> Employee:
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


class TestEmployerDialog:
    """The employer profile form."""

    def test_save_persists_new_employer(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.legal_name_edit.setText("Acme Ltd")
        dialog.business_number_edit.setText("123456789RP0001")
        dialog.default_province_combo.setCurrentIndex(dialog.default_province_combo.findData("ON"))

        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        stored = get_employer(db_path=initialized_db)
        assert stored is not None
        assert stored.legal_name == "Acme Ltd"
        assert stored.default_province == "ON"

    def test_loads_existing_employer(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_employer(
            Employer(legal_name="Existing Co", operating_name="ExCo"),
            db_path=initialized_db,
        )
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog.legal_name_edit.text() == "Existing Co"
        assert dialog.operating_name_edit.text() == "ExCo"

    def test_box50_registration_number_persists(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.legal_name_edit.setText("Acme Ltd")
        dialog.rpp_dpsp_registration_number_edit.setText("1234567")

        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        stored = get_employer(db_path=initialized_db)
        assert stored is not None and stored.rpp_dpsp_registration_number == "1234567"

    def test_proprietor_fields_hidden_until_unincorporated(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # Default kind is blank/unspecified → proprietor SIN group hidden.
        assert not dialog._proprietor_group.isVisibleTo(dialog)
        # Incorporated → still hidden.
        dialog.employer_kind_combo.setCurrentIndex(
            dialog.employer_kind_combo.findData("incorporated")
        )
        assert not dialog._proprietor_group.isVisibleTo(dialog)
        # Sole proprietor → revealed.
        dialog.employer_kind_combo.setCurrentIndex(
            dialog.employer_kind_combo.findData("sole_proprietor")
        )
        assert dialog._proprietor_group.isVisibleTo(dialog)

    def test_unincorporated_kind_and_sin_persist(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.legal_name_edit.setText("Jane Doe Plumbing")
        dialog.employer_kind_combo.setCurrentIndex(
            dialog.employer_kind_combo.findData("partnership")
        )
        dialog.proprietor1_sin_field.setText("046 454 286")
        dialog.proprietor2_sin_field.setText("193456787")

        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        stored = get_employer(db_path=initialized_db)
        assert stored is not None
        assert stored.employer_kind == "partnership"
        assert stored.proprietor1_sin == "046454286"
        assert stored.proprietor2_sin == "193456787"

    def test_incorporated_does_not_persist_stray_proprietor_sin(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        # A SIN typed then the kind switched back to incorporated is not saved.
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.legal_name_edit.setText("Acme Ltd")
        dialog.employer_kind_combo.setCurrentIndex(
            dialog.employer_kind_combo.findData("sole_proprietor")
        )
        dialog.proprietor1_sin_field.setText("046454286")
        dialog.employer_kind_combo.setCurrentIndex(
            dialog.employer_kind_combo.findData("incorporated")
        )

        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        stored = get_employer(db_path=initialized_db)
        assert stored is not None
        assert stored.employer_kind == "incorporated"
        assert stored.proprietor1_sin is None

    def test_invalid_proprietor_sin_shows_error_and_does_not_accept(
        self, qtbot: QtBot, initialized_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warnings: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            employer_dialog_module.QMessageBox,
            "warning",
            lambda *args, **kwargs: warnings.append(args),
        )
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.legal_name_edit.setText("Jane Doe Plumbing")
        dialog.employer_kind_combo.setCurrentIndex(
            dialog.employer_kind_combo.findData("sole_proprietor")
        )
        dialog.proprietor1_sin_field.setText("123456789")  # Luhn-invalid

        _click_save(dialog)

        assert warnings  # a validation warning was shown
        # The invalid SIN's digits never reach the message box.
        message = "".join(str(arg) for warning in warnings for arg in warning)
        assert "123456789" not in message
        assert dialog.result() != QDialog.DialogCode.Accepted

    def test_blank_legal_name_shows_error_and_does_not_accept(
        self, qtbot: QtBot, initialized_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warnings: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            employer_dialog_module.QMessageBox,
            "warning",
            lambda *args, **kwargs: warnings.append(args),
        )
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.legal_name_edit.setText("")

        _click_save(dialog)

        assert warnings  # a validation warning was shown
        assert dialog.result() != QDialog.DialogCode.Accepted
        assert get_employer(db_path=initialized_db) is None


class TestSettingsDialog:
    """The application settings form."""

    def test_save_persists_changes(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.payment_default_combo.setCurrentIndex(dialog.payment_default_combo.findData("eft"))
        dialog.next_cheque_number_spin.setValue(500)
        dialog.default_province_combo.setCurrentIndex(dialog.default_province_combo.findData("BC"))
        dialog.paystub_show_ytd_check.setChecked(False)

        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        stored = load_app_settings(db_path=initialized_db)
        assert stored.payment_default == "eft"
        assert stored.next_cheque_number == 500
        assert stored.default_province == "BC"
        assert stored.paystub_show_ytd is False

    def test_loads_persisted_values(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # Fresh DB → defaults are shown.
        assert dialog.payment_default_combo.currentData() == "ask"


class TestEmployeeDialog:
    """The employee add/edit form."""

    def test_add_persists_employee(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.employee_number_edit.setText("E010")
        dialog.first_name_edit.setText("Sam")
        dialog.last_name_edit.setText("Lee")
        dialog.sin_field.setText("046454286")
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        dialog.pay_rate_field.setText("2000.00")

        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        saved = dialog.saved_employee()
        assert saved is not None and saved.id is not None
        stored = get_employee(saved.id, db_path=initialized_db)
        assert stored is not None
        assert stored.employee_number == "E010"
        assert stored.sin == "046454286"
        assert stored.pay_rate == Decimal("2000.00")

    def test_dental_benefit_code_defaults_blank_and_persists(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # No code is pre-picked — no silent default.
        assert dialog.dental_benefit_combo.currentData() is None

        dialog.employee_number_edit.setText("E013")
        dialog.first_name_edit.setText("Dee")
        dialog.last_name_edit.setText("Tal")
        dialog.sin_field.setText("046454286")
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        dialog.pay_rate_field.setText("2000.00")
        dialog.dental_benefit_combo.setCurrentIndex(dialog.dental_benefit_combo.findData(3))

        _click_save(dialog)

        saved = dialog.saved_employee()
        assert saved is not None and saved.id is not None
        stored = get_employee(saved.id, db_path=initialized_db)
        assert stored is not None and stored.dental_benefit_code == 3

    def test_employment_code_defaults_blank_and_persists(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # Box 29 defaults to standard employment (no code, RC4120 — no silent default).
        assert dialog.employment_code_combo.currentData() is None

        dialog.employee_number_edit.setText("E015")
        dialog.first_name_edit.setText("Finn")
        dialog.last_name_edit.setText("Fisher")
        dialog.sin_field.setText("046454286")
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        dialog.pay_rate_field.setText("2000.00")
        # Code 17 — self-employed fisher.
        dialog.employment_code_combo.setCurrentIndex(dialog.employment_code_combo.findData(17))

        _click_save(dialog)

        saved = dialog.saved_employee()
        assert saved is not None and saved.id is not None
        stored = get_employee(saved.id, db_path=initialized_db)
        assert stored is not None and stored.employment_code == 17

    def test_box28_exemptions_and_new_defaults_persist(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.employee_number_edit.setText("E014")
        dialog.first_name_edit.setText("Ex")
        dialog.last_name_edit.setText("Empt")
        dialog.sin_field.setText("046454286")
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        dialog.pay_rate_field.setText("2000.00")
        dialog.rpp_default_field.setText("100.00")
        dialog.group_rrsp_default_field.setText("40.00")
        dialog.charitable_donations_default_field.setText("15.00")
        # Reason-coded exemptions replace the box-28-only checkboxes.
        dialog.cpp_exempt_reason_combo.setCurrentIndex(
            dialog.cpp_exempt_reason_combo.findData("excluded_employment")
        )
        dialog.ei_exempt_reason_combo.setCurrentIndex(
            dialog.ei_exempt_reason_combo.findData("controlling_shareholder")
        )
        # New TD1 engine inputs round-trip too.
        dialog.prescribed_zone_field.setText("2200.00")
        dialog.authorized_annual_deductions_field.setText("500.00")
        # Ontario province → the dependant-count rows are shown (not hidden); set them.
        assert not dialog._on_dependants_container.isHidden()
        dialog.on_dependants_spin.setValue(2)
        dialog.on_disabled_dependants_spin.setValue(1)
        dialog.no_income_tax_check.setChecked(True)

        _click_save(dialog)

        saved = dialog.saved_employee()
        assert saved is not None and saved.id is not None
        stored = get_employee(saved.id, db_path=initialized_db)
        assert stored is not None
        assert stored.cpp_exempt_reason == "excluded_employment"
        assert stored.ei_exempt_reason == "controlling_shareholder"
        assert stored.has_cpp_exemption is True
        assert stored.has_ei_exemption is True
        assert stored.prescribed_zone_deduction == Decimal("2200.00")
        assert stored.authorized_annual_deductions == Decimal("500.00")
        assert stored.on_dependants_count == 2
        assert stored.on_disabled_dependants_count == 1
        assert stored.no_income_tax is True
        assert stored.group_rrsp_default == Decimal("40.00")
        assert stored.charitable_donations_default == Decimal("15.00")

    def test_conditional_rows_toggle_by_province_and_reason(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # Ontario dependant rows show only for an Ontario province of employment.
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        assert not dialog._on_dependants_container.isHidden()
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("AB")
        )
        assert dialog._on_dependants_container.isHidden()
        # The CPT30 date row shows only for a CPT30 election reason.
        dialog.cpp_exempt_reason_combo.setCurrentIndex(
            dialog.cpp_exempt_reason_combo.findData("cpt30_election")
        )
        assert not dialog._cpt30_container.isHidden()
        dialog.cpp_exempt_reason_combo.setCurrentIndex(
            dialog.cpp_exempt_reason_combo.findData("none")
        )
        assert dialog._cpt30_container.isHidden()

    def test_multiple_employers_nudges_claim_codes_to_zero(
        self, qtbot: QtBot, initialized_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            employee_dialog_module.QMessageBox,
            "question",
            lambda *a, **k: employee_dialog_module.QMessageBox.StandardButton.Yes,
        )
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.employee_number_edit.setText("E016")
        dialog.first_name_edit.setText("Multi")
        dialog.last_name_edit.setText("Job")
        dialog.sin_field.setText("046454286")
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        dialog.pay_rate_field.setText("2000.00")
        dialog.td1_federal_spin.setValue(3)
        dialog.td1_provincial_spin.setValue(2)
        dialog.multiple_employers_check.setChecked(True)

        _click_save(dialog)

        saved = dialog.saved_employee()
        assert saved is not None
        assert saved.multiple_employers is True
        assert saved.td1_federal_claim_code == 0
        assert saved.td1_provincial_claim_code == 0

    def test_group_rrsp_over_rpp_shows_error(
        self, qtbot: QtBot, initialized_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warnings: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            employee_dialog_module.QMessageBox,
            "warning",
            lambda *args, **kwargs: warnings.append(args),
        )
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.employee_number_edit.setText("E015")
        dialog.first_name_edit.setText("Bad")
        dialog.last_name_edit.setText("Split")
        dialog.sin_field.setText("046454286")
        dialog.province_of_employment_combo.setCurrentIndex(
            dialog.province_of_employment_combo.findData("ON")
        )
        dialog.pay_rate_field.setText("2000.00")
        dialog.rpp_default_field.setText("50.00")
        dialog.group_rrsp_default_field.setText("60.00")  # exceeds RPP

        _click_save(dialog)

        assert warnings  # validation warning shown
        assert dialog.result() != QDialog.DialogCode.Accepted

    def test_invalid_sin_shows_error_and_does_not_save(
        self, qtbot: QtBot, initialized_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warnings: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            employee_dialog_module.QMessageBox,
            "warning",
            lambda *args, **kwargs: warnings.append(args),
        )
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.employee_number_edit.setText("E011")
        dialog.first_name_edit.setText("Bad")
        dialog.last_name_edit.setText("Sin")
        dialog.sin_field.setText("123456789")  # fails Luhn
        dialog.pay_rate_field.setText("2000.00")

        _click_save(dialog)

        assert warnings
        assert dialog.result() != QDialog.DialogCode.Accepted
        assert dialog.saved_employee() is None

    def test_blank_pay_rate_shows_error(
        self, qtbot: QtBot, initialized_db: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        warnings: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            employee_dialog_module.QMessageBox,
            "warning",
            lambda *args, **kwargs: warnings.append(args),
        )
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.employee_number_edit.setText("E012")
        dialog.first_name_edit.setText("No")
        dialog.last_name_edit.setText("Rate")
        dialog.sin_field.setText("046454286")
        # pay_rate left blank — required money field.

        _click_save(dialog)

        assert warnings
        assert dialog.result() != QDialog.DialogCode.Accepted

    def test_edit_loads_and_updates(self, qtbot: QtBot, initialized_db: Path) -> None:
        created = create_employee(_make_employee(), db_path=initialized_db)
        dialog = EmployeeDialog(employee=created, db_path=initialized_db)
        qtbot.addWidget(dialog)
        # Existing values are loaded.
        assert dialog.employee_number_edit.text() == "E001"
        assert dialog.pay_rate_field.value() == Decimal("2500.00")

        dialog.pay_rate_field.setText("2750.00")
        _click_save(dialog)

        assert dialog.result() == QDialog.DialogCode.Accepted
        assert created.id is not None
        stored = get_employee(created.id, db_path=initialized_db)
        assert stored is not None
        assert stored.pay_rate == Decimal("2750.00")

    def test_add_defaults_province_from_settings(self, qtbot: QtBot, initialized_db: Path) -> None:
        from payette.models import AppSettings
        from payette.services import save_app_settings

        save_app_settings(AppSettings(default_province="MB"), db_path=initialized_db)
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog.province_of_employment_combo.currentData() == "MB"


class TestEmployeeListDialog:
    """The employee list view."""

    def test_lists_employees(self, qtbot: QtBot, initialized_db: Path) -> None:
        create_employee(_make_employee(employee_number="E001"), db_path=initialized_db)
        create_employee(_make_employee(employee_number="E002"), db_path=initialized_db)
        dialog = EmployeeListDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog._model.rowCount() == 2

    def test_refresh_reflects_new_rows(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployeeListDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog._model.rowCount() == 0
        create_employee(_make_employee(), db_path=initialized_db)
        dialog.refresh()
        assert dialog._model.rowCount() == 1

    def test_row_stores_non_sensitive_columns_only(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        create_employee(_make_employee(), db_path=initialized_db)
        dialog = EmployeeListDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # The list shows number/name/province/period/status — never the SIN.
        row_texts = [
            dialog._model.item(0, col).text() for col in range(dialog._model.columnCount())
        ]
        assert "046454286" not in row_texts
        assert "E001" in row_texts
        assert "Jane Doe" in row_texts


def test_settings_dialog_module_importable() -> None:
    """The settings dialog module exposes its dialog (import sanity)."""
    assert settings_dialog_module.SettingsDialog is SettingsDialog
