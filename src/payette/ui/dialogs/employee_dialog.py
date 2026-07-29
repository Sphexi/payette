# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The employee add/edit dialog.

A modal form covering the full employee profile: identity, sensitive PII (SIN and
date of birth), address/contact, payroll parameters (province of employment, pay
period/rate/type, TD1 claim codes, additional tax, RPP/union defaults),
employment lifecycle, payment method, and EFT banking. It builds a validated
:class:`~payette.models.employee.Employee` and creates or updates it via
:mod:`payette.services`.

The SIN and banking fields are sensitive PII: they are entered and stored, but
this dialog never logs them and its validation messages never echo their values.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError
from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.employee import DENTAL_BENEFIT_CODES, EMPLOYMENT_CODES, Employee
from payette.services import (
    create_employee,
    load_app_settings,
    update_employee,
)
from payette.ui import help_text
from payette.ui.dialogs._form_helpers import (
    format_validation_error,
    province_combo,
    selected_province,
    set_province,
    size_form_dialog,
    text_or_none,
)
from payette.ui.widgets import MoneyField, SinField

_logger = get_logger("payette.ui.employee_dialog")

# Pay-period options shown in the combo box: (label, periods-per-year).
_PAY_PERIOD_OPTIONS: tuple[tuple[str, int], ...] = (
    ("Weekly (52)", 52),
    ("Bi-weekly (26)", 26),
    ("Semi-monthly (24)", 24),
    ("Monthly (12)", 12),
)

# Short code combos shown with a proper-cased label but storing the internal value
# unchanged (no raw lowercase in dropdowns). "EFT" stays an all-caps acronym, so
# an explicit label map is used rather than title-case.
_PAY_TYPE_OPTIONS: tuple[tuple[str, str], ...] = (("Salary", "salary"), ("Hourly", "hourly"))
_STATUS_OPTIONS: tuple[tuple[str, str], ...] = (("Active", "active"), ("Terminated", "terminated"))
_PAYMENT_METHOD_OPTIONS: tuple[tuple[str, str], ...] = (("Cheque", "cheque"), ("EFT", "eft"))

# CPP/QPP and EI exemption reasons shown in their combos: (label, stored value).
# The stored values match payette.models.employee.CPP_EXEMPT_REASONS /
# EI_EXEMPT_REASONS.
_CPP_EXEMPT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Not exempt — contributes to CPP/QPP", "none"),
    ("Age (18/70) — handled automatically", "age"),
    ("CPT30 election — stopped contributing", "cpt30_election"),
    ("Excluded employment (not pensionable)", "excluded_employment"),
    ("Other confirmed exemption", "other"),
)
_EI_EXEMPT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Not exempt — pays EI", "none"),
    ("Controls more than 40% of voting shares", "controlling_shareholder"),
    ("Non-arm's-length employment", "non_arms_length"),
    ("Excluded employment (not insurable)", "excluded_employment"),
    ("Other confirmed exemption", "other"),
)

# A sensible default date of birth for a new employee (operator overrides it).
_DEFAULT_DOB = QDate(1990, 1, 1)
_ISO_DATE_FORMAT = "yyyy-MM-dd"


class EmployeeDialog(QDialog):
    """Modal dialog to add a new employee or edit an existing one.

    Pass ``employee=None`` to add; pass an existing
    :class:`~payette.models.employee.Employee` to edit it. Field widgets are
    exposed as attributes for direct test entry. Validation lives in the model;
    persistence in the service layer.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        employee: Employee | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the form and populate it (defaults for add, values for edit).

        Args:
            parent: Optional parent widget.
            employee: The employee to edit, or ``None`` to add a new one.
            db_path: Optional database target for the service calls. Defaults to
                the configured database.
        """
        super().__init__(parent)
        self._db_path = db_path
        self._employee = employee
        self._saved: Employee | None = None
        self.setWindowTitle("Edit Employee" if employee else "Add Employee")
        self.setModal(True)

        # --- Identity & PII ---
        self.employee_number_edit = QLineEdit()
        self.first_name_edit = QLineEdit()
        self.middle_name_edit = QLineEdit()
        self.last_name_edit = QLineEdit()
        self.sin_field = SinField()
        self.dob_edit = QDateEdit()
        self.dob_edit.setCalendarPopup(True)
        self.dob_edit.setDisplayFormat(_ISO_DATE_FORMAT)
        self.dob_edit.setDate(_DEFAULT_DOB)

        # --- Address & contact ---
        self.address_line1_edit = QLineEdit()
        self.address_line2_edit = QLineEdit()
        self.city_edit = QLineEdit()
        self.province_edit = QLineEdit()
        self.postal_code_edit = QLineEdit()
        self.country_edit = QLineEdit()
        self.email_edit = QLineEdit()
        self.phone_edit = QLineEdit()
        # Department / cost-centre — free-text label used only to group the
        # cost-of-labour report; no engine or tax effect.
        self.department_edit = QLineEdit()

        # --- Payroll parameters ---
        self.province_of_employment_combo = province_combo(include_blank=False)
        self.pay_period_combo = self._build_pay_period_combo()
        self.pay_rate_field = MoneyField()
        self.pay_type_combo = self._build_combo(_PAY_TYPE_OPTIONS)
        self.td1_federal_spin = self._build_claim_spin()
        self.td1_provincial_spin = self._build_claim_spin()
        self.additional_tax_field = MoneyField()
        self.rpp_default_field = MoneyField()
        self.group_rrsp_default_field = MoneyField()
        self.group_rrsp_default_field.setToolTip(help_text.EMPLOYEE["group_rrsp_default"])
        self.charitable_donations_default_field = MoneyField()
        self.charitable_donations_default_field.setToolTip(
            help_text.EMPLOYEE["charitable_donations_default"]
        )
        self.union_dues_default_field = MoneyField()
        # Reason-coded CPP/QPP and EI exemptions — replace the old box-28-only
        # checkboxes; the reason now drives the period calc too.
        self.cpp_exempt_reason_combo = self._build_combo(_CPP_EXEMPT_OPTIONS)
        self.ei_exempt_reason_combo = self._build_combo(_EI_EXEMPT_OPTIONS)
        # CPT30 election effective date — shown only when the CPP reason is a CPT30
        # election. Always a valid date; sent to the model only for that reason.
        self.cpt30_effective_date_edit = QDateEdit()
        self.cpt30_effective_date_edit.setCalendarPopup(True)
        self.cpt30_effective_date_edit.setDisplayFormat(_ISO_DATE_FORMAT)
        self.cpt30_effective_date_edit.setDate(QDate(2026, 1, 1))
        # TD1 tax inputs: HD prescribed zone, F1 authorised deductions, Ontario
        # tax-reduction dependant counts (factor Y, ON only), the no-income-tax
        # and multiple-employers TD1 checkboxes.
        self.prescribed_zone_field = MoneyField()
        self.authorized_annual_deductions_field = MoneyField()
        self.on_dependants_spin = self._build_count_spin()
        self.on_disabled_dependants_spin = self._build_count_spin()
        self.no_income_tax_check = QCheckBox(
            "Deduct no income tax — total income is less than the total claim amount (TD1)"
        )
        self.multiple_employers_check = QCheckBox(
            "More than one employer or payer at the same time (TD1 — claim code 0)"
        )
        self.dental_benefit_combo = self._build_dental_combo()
        self.employment_code_combo = self._build_employment_code_combo()

        # --- Employment lifecycle ---
        self.hire_date_check, self.hire_date_edit = self._build_optional_date()
        self.status_combo = self._build_combo(_STATUS_OPTIONS)
        self.termination_date_check, self.termination_date_edit = self._build_optional_date()

        # --- Payment ---
        self.payment_method_combo = self._build_combo(_PAYMENT_METHOD_OPTIONS)
        self.bank_institution_edit = QLineEdit()
        self.bank_transit_edit = QLineEdit()
        self.bank_account_edit = QLineEdit()

        self._apply_help_text()
        self._build_layout()
        # Province-of-employment and CPP-reason changes toggle the Ontario dependant
        # and CPT30 rows; refresh once now to set their initial visibility.
        self.province_of_employment_combo.currentIndexChanged.connect(self._update_conditional_rows)
        self.cpp_exempt_reason_combo.currentIndexChanged.connect(self._update_conditional_rows)
        if employee is None:
            self._apply_new_defaults()
        else:
            self._load(employee)
        self._update_conditional_rows()

    def _update_conditional_rows(self) -> None:
        """Show the Ontario-only and CPT30-only rows only when they apply."""
        is_ontario = selected_province(self.province_of_employment_combo) == "ON"
        self._on_dependants_container.setVisible(is_ontario)
        is_cpt30 = self.cpp_exempt_reason_combo.currentData() == "cpt30_election"
        self._cpt30_container.setVisible(is_cpt30)

    # -- help text ----------------------------------------------------------

    def _apply_help_text(self) -> None:
        """Attach field-level tooltips (and TD1 "What's This?" strings)."""
        self.employee_number_edit.setToolTip(help_text.EMPLOYEE["employee_number"])
        self.first_name_edit.setToolTip(help_text.EMPLOYEE["first_name"])
        self.middle_name_edit.setToolTip(help_text.EMPLOYEE["middle_name"])
        self.last_name_edit.setToolTip(help_text.EMPLOYEE["last_name"])
        self.sin_field.setToolTip(help_text.EMPLOYEE["sin"])
        self.dob_edit.setToolTip(help_text.EMPLOYEE["dob"])
        self.address_line1_edit.setToolTip(help_text.EMPLOYEE["address_line1"])
        self.address_line2_edit.setToolTip(help_text.EMPLOYEE["address_line2"])
        self.city_edit.setToolTip(help_text.EMPLOYEE["city"])
        self.province_edit.setToolTip(help_text.EMPLOYEE["province"])
        self.postal_code_edit.setToolTip(help_text.EMPLOYEE["postal_code"])
        self.country_edit.setToolTip(help_text.EMPLOYEE["country"])
        self.email_edit.setToolTip(help_text.EMPLOYEE["email"])
        self.phone_edit.setToolTip(help_text.EMPLOYEE["phone"])
        self.province_of_employment_combo.setToolTip(help_text.EMPLOYEE["province_of_employment"])
        self.pay_period_combo.setToolTip(help_text.EMPLOYEE["pay_period"])
        self.pay_rate_field.setToolTip(help_text.EMPLOYEE["pay_rate"])
        self.pay_type_combo.setToolTip(help_text.EMPLOYEE["pay_type"])
        self.td1_federal_spin.setToolTip(help_text.EMPLOYEE["td1_federal"])
        self.td1_federal_spin.setWhatsThis(help_text.WHATS_THIS["employee.td1_federal"])
        self.td1_provincial_spin.setToolTip(help_text.EMPLOYEE["td1_provincial"])
        self.td1_provincial_spin.setWhatsThis(help_text.WHATS_THIS["employee.td1_provincial"])
        self.additional_tax_field.setToolTip(help_text.EMPLOYEE["additional_tax"])
        self.rpp_default_field.setToolTip(help_text.EMPLOYEE["rpp_default"])
        self.union_dues_default_field.setToolTip(help_text.EMPLOYEE["union_dues_default"])
        self.cpp_exempt_reason_combo.setToolTip(help_text.EMPLOYEE["cpp_exempt_reason"])
        self.cpp_exempt_reason_combo.setWhatsThis(help_text.WHATS_THIS["employee.cpp_exempt"])
        self.ei_exempt_reason_combo.setToolTip(help_text.EMPLOYEE["ei_exempt_reason"])
        self.ei_exempt_reason_combo.setWhatsThis(help_text.WHATS_THIS["employee.ei_exempt"])
        self.cpt30_effective_date_edit.setToolTip(help_text.EMPLOYEE["cpt30_effective_date"])
        self.prescribed_zone_field.setToolTip(help_text.EMPLOYEE["prescribed_zone_deduction"])
        self.authorized_annual_deductions_field.setToolTip(
            help_text.EMPLOYEE["authorized_annual_deductions"]
        )
        self.on_dependants_spin.setToolTip(help_text.EMPLOYEE["on_dependants_count"])
        self.on_disabled_dependants_spin.setToolTip(
            help_text.EMPLOYEE["on_disabled_dependants_count"]
        )
        self.no_income_tax_check.setToolTip(help_text.EMPLOYEE["no_income_tax"])
        self.multiple_employers_check.setToolTip(help_text.EMPLOYEE["multiple_employers"])
        self.dental_benefit_combo.setToolTip(help_text.EMPLOYEE["dental_benefit"])
        self.employment_code_combo.setToolTip(help_text.EMPLOYEE["employment_code"])
        self.hire_date_check.setToolTip(help_text.EMPLOYEE["hire_date_check"])
        self.hire_date_edit.setToolTip(help_text.EMPLOYEE["hire_date"])
        self.status_combo.setToolTip(help_text.EMPLOYEE["status"])
        self.termination_date_check.setToolTip(help_text.EMPLOYEE["termination_date_check"])
        self.termination_date_edit.setToolTip(help_text.EMPLOYEE["termination_date"])
        self.payment_method_combo.setToolTip(help_text.EMPLOYEE["payment_method"])
        self.bank_institution_edit.setToolTip(help_text.EMPLOYEE["bank_institution"])
        self.bank_transit_edit.setToolTip(help_text.EMPLOYEE["bank_transit"])
        self.bank_account_edit.setToolTip(help_text.EMPLOYEE["bank_account"])

    # -- widget factories ---------------------------------------------------

    @staticmethod
    def _build_combo(options: tuple[tuple[str, str], ...]) -> QComboBox:
        """Return a combo box of ``(display label, stored value)`` items.

        The label is what the operator reads (proper-cased) and the value is the
        internal code the model stores, so the display can be cleaned up without
        touching persisted values.
        """
        combo = QComboBox()
        for label, value in options:
            combo.addItem(label, value)
        return combo

    @staticmethod
    def _build_pay_period_combo() -> QComboBox:
        """Return the pay-period combo (label shown, periods/year as data)."""
        combo = QComboBox()
        for label, periods in _PAY_PERIOD_OPTIONS:
            combo.addItem(label, periods)
        return combo

    @staticmethod
    def _build_dental_combo() -> QComboBox:
        """Return the T4 box-45 dental-benefits combo (blank default, codes 1-5).

        The first item is a blank ``— select —`` with ``None`` data so no code is
        pre-picked (no silent default); the T4 filing path refuses to emit a slip
        until a code is chosen.
        """
        combo = QComboBox()
        combo.addItem("— select —", None)
        for code, label in DENTAL_BENEFIT_CODES.items():
            combo.addItem(f"{code} — {label}", code)
        return combo

    @staticmethod
    def _build_employment_code_combo() -> QComboBox:
        """Return the T4 box-29 employment-code combo (blank default, codes 11-17).

        The first item is a blank ``— standard —`` with ``None`` data so no code
        is pre-picked (RC4120: box 29 is blank for ordinary employment; no silent
        default). Codes 11/12/13/17 require box 14 to be blank; the T4 filing path
        enforces that.
        """
        combo = QComboBox()
        combo.addItem("— standard employment —", None)
        for code, label in EMPLOYMENT_CODES.items():
            combo.addItem(f"{code} — {label}", code)
        return combo

    @staticmethod
    def _build_claim_spin() -> QSpinBox:
        """Return a 0-10 TD1 claim-code spin box (default 1)."""
        spin = QSpinBox()
        spin.setRange(0, 10)
        spin.setValue(1)
        return spin

    @staticmethod
    def _build_count_spin() -> QSpinBox:
        """Return a non-negative dependant-count spin box (default 0)."""
        spin = QSpinBox()
        spin.setRange(0, 99)
        spin.setValue(0)
        return spin

    @staticmethod
    def _build_optional_date() -> tuple[QCheckBox, QDateEdit]:
        """Return a (checkbox, date edit) pair for an optional date field.

        The date edit is enabled only while the checkbox is ticked; an unticked
        checkbox means the date is ``None``.
        """
        check = QCheckBox("Set")
        edit = QDateEdit()
        edit.setCalendarPopup(True)
        edit.setDisplayFormat(_ISO_DATE_FORMAT)
        edit.setDate(QDate(2026, 1, 1))
        edit.setEnabled(False)
        check.toggled.connect(edit.setEnabled)
        return check, edit

    # -- layout -------------------------------------------------------------

    def _build_layout(self) -> None:
        """Assemble the grouped form inside a scroll area, plus the button box."""
        content = QWidget()
        outer = QVBoxLayout(content)

        identity = QGroupBox("Identity")
        identity_form = QFormLayout(identity)
        identity_form.addRow("Employee number *", self.employee_number_edit)
        identity_form.addRow("First name *", self.first_name_edit)
        identity_form.addRow("Middle name", self.middle_name_edit)
        identity_form.addRow("Last name *", self.last_name_edit)
        identity_form.addRow("SIN *", self.sin_field)
        identity_form.addRow("Date of birth *", self.dob_edit)
        outer.addWidget(identity)

        # "&&" renders a literal ampersand; a lone "&" is a Qt mnemonic marker that
        # underlines the following character.
        address = QGroupBox("Address && Contact")
        address_form = QFormLayout(address)
        address_form.addRow("Address line 1", self.address_line1_edit)
        address_form.addRow("Address line 2", self.address_line2_edit)
        address_form.addRow("City", self.city_edit)
        address_form.addRow("Province", self.province_edit)
        address_form.addRow("Postal code", self.postal_code_edit)
        address_form.addRow("Country", self.country_edit)
        address_form.addRow("Email", self.email_edit)
        address_form.addRow("Phone", self.phone_edit)
        address_form.addRow("Department / cost-centre", self.department_edit)
        outer.addWidget(address)

        payroll = QGroupBox("Payroll")
        payroll_form = QFormLayout(payroll)
        payroll_form.addRow("Province of employment *", self.province_of_employment_combo)
        payroll_form.addRow("Pay period *", self.pay_period_combo)
        payroll_form.addRow("Pay rate *", self.pay_rate_field)
        payroll_form.addRow("Pay type *", self.pay_type_combo)
        payroll_form.addRow("TD1 federal claim code", self.td1_federal_spin)
        payroll_form.addRow("TD1 provincial claim code", self.td1_provincial_spin)
        payroll_form.addRow("Additional tax", self.additional_tax_field)
        payroll_form.addRow("RPP default", self.rpp_default_field)
        payroll_form.addRow("— of which group RRSP", self.group_rrsp_default_field)
        payroll_form.addRow(
            "Charitable donations default (box 46)", self.charitable_donations_default_field
        )
        payroll_form.addRow("Union dues default", self.union_dues_default_field)
        payroll_form.addRow("CPP/QPP exemption", self.cpp_exempt_reason_combo)
        # CPT30 effective date — a spanning container row shown only for a CPT30 reason.
        self._cpt30_container = QWidget()
        cpt30_form = QFormLayout(self._cpt30_container)
        cpt30_form.setContentsMargins(0, 0, 0, 0)
        cpt30_form.addRow("CPT30 effective date", self.cpt30_effective_date_edit)
        payroll_form.addRow(self._cpt30_container)
        payroll_form.addRow("EI exemption", self.ei_exempt_reason_combo)
        payroll_form.addRow("Prescribed-zone deduction (HD)", self.prescribed_zone_field)
        payroll_form.addRow(
            "Authorized annual deductions (F1)", self.authorized_annual_deductions_field
        )
        # Ontario tax-reduction dependant counts (factor Y) — spanning container row
        # shown only when the province of employment is Ontario.
        self._on_dependants_container = QWidget()
        on_form = QFormLayout(self._on_dependants_container)
        on_form.setContentsMargins(0, 0, 0, 0)
        on_form.addRow(
            "Ontario tax reduction — dependent children (under 19)", self.on_dependants_spin
        )
        on_form.addRow(
            "Ontario tax reduction — disabled/infirm dependants",
            self.on_disabled_dependants_spin,
        )
        payroll_form.addRow(self._on_dependants_container)
        payroll_form.addRow("No income tax (TD1)", self.no_income_tax_check)
        payroll_form.addRow("Multiple employers (TD1)", self.multiple_employers_check)
        payroll_form.addRow(
            "Dental benefits — T4 box 45 (required to file)", self.dental_benefit_combo
        )
        payroll_form.addRow(
            "Employment code — T4 box 29 (special workers)", self.employment_code_combo
        )
        outer.addWidget(payroll)

        lifecycle = QGroupBox("Employment")
        lifecycle_form = QFormLayout(lifecycle)
        lifecycle_form.addRow(
            "Hire date", self._date_row(self.hire_date_check, self.hire_date_edit)
        )
        lifecycle_form.addRow("Status", self.status_combo)
        lifecycle_form.addRow(
            "Termination date",
            self._date_row(self.termination_date_check, self.termination_date_edit),
        )
        outer.addWidget(lifecycle)

        payment = QGroupBox("Payment && Banking")
        payment_form = QFormLayout(payment)
        payment_form.addRow("Payment method", self.payment_method_combo)
        payment_form.addRow("Bank institution", self.bank_institution_edit)
        payment_form.addRow("Bank transit", self.bank_transit_edit)
        payment_form.addRow("Bank account", self.bank_account_edit)
        outer.addWidget(payment)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setWidget(content)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.accepted.connect(self._on_save)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self._scroll)
        layout.addWidget(self._buttons)

        # Widen the modal to fit its widest field + label so it never needs a
        # horizontal scrollbar; vertical scrolling handles the height.
        size_form_dialog(self, self._scroll)

    @staticmethod
    def _date_row(check: QCheckBox, edit: QDateEdit) -> QWidget:
        """Wrap an optional-date checkbox + edit into a single row widget."""
        row = QWidget()
        box = QHBoxLayout(row)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(check)
        box.addWidget(edit)
        return row

    # -- population ---------------------------------------------------------

    def _apply_new_defaults(self) -> None:
        """Seed a fresh add-form: default province from settings, country CA."""
        self.country_edit.setText("CA")
        settings = load_app_settings(db_path=self._db_path)
        if settings.default_province is not None:
            set_province(self.province_of_employment_combo, settings.default_province)

    def _load(self, employee: Employee) -> None:
        """Populate every field from an existing employee for editing."""
        self.employee_number_edit.setText(employee.employee_number)
        self.first_name_edit.setText(employee.first_name)
        self.middle_name_edit.setText(employee.middle_name or "")
        self.last_name_edit.setText(employee.last_name)
        self.sin_field.set_value(employee.sin)
        self.dob_edit.setDate(self._to_qdate(employee.date_of_birth))

        self.address_line1_edit.setText(employee.address_line1 or "")
        self.address_line2_edit.setText(employee.address_line2 or "")
        self.city_edit.setText(employee.city or "")
        self.province_edit.setText(employee.province or "")
        self.postal_code_edit.setText(employee.postal_code or "")
        self.country_edit.setText(employee.country)
        self.email_edit.setText(employee.email or "")
        self.phone_edit.setText(employee.phone or "")
        self.department_edit.setText(employee.department or "")

        set_province(self.province_of_employment_combo, employee.province_of_employment)
        self._select_data(self.pay_period_combo, employee.pay_period)
        self.pay_rate_field.set_value(employee.pay_rate)
        self._select_data(self.pay_type_combo, employee.pay_type)
        self.td1_federal_spin.setValue(employee.td1_federal_claim_code)
        self.td1_provincial_spin.setValue(employee.td1_provincial_claim_code)
        self.additional_tax_field.set_value(employee.additional_tax)
        self.rpp_default_field.set_value(employee.rpp_default)
        self.group_rrsp_default_field.set_value(employee.group_rrsp_default)
        self.charitable_donations_default_field.set_value(employee.charitable_donations_default)
        self.union_dues_default_field.set_value(employee.union_dues_default)
        self._select_data(self.cpp_exempt_reason_combo, employee.cpp_exempt_reason)
        self._select_data(self.ei_exempt_reason_combo, employee.ei_exempt_reason)
        if employee.cpt30_effective_date is not None:
            self.cpt30_effective_date_edit.setDate(self._to_qdate(employee.cpt30_effective_date))
        self.prescribed_zone_field.set_value(employee.prescribed_zone_deduction)
        self.authorized_annual_deductions_field.set_value(employee.authorized_annual_deductions)
        self.on_dependants_spin.setValue(employee.on_dependants_count)
        self.on_disabled_dependants_spin.setValue(employee.on_disabled_dependants_count)
        self.no_income_tax_check.setChecked(employee.no_income_tax)
        self.multiple_employers_check.setChecked(employee.multiple_employers)
        self._select_data(self.dental_benefit_combo, employee.dental_benefit_code)
        self._select_data(self.employment_code_combo, employee.employment_code)

        self._set_optional_date(self.hire_date_check, self.hire_date_edit, employee.hire_date)
        self._select_data(self.status_combo, employee.status)
        self._set_optional_date(
            self.termination_date_check, self.termination_date_edit, employee.termination_date
        )

        self._select_data(self.payment_method_combo, employee.payment_method)
        self.bank_institution_edit.setText(employee.bank_institution or "")
        self.bank_transit_edit.setText(employee.bank_transit or "")
        self.bank_account_edit.setText(employee.bank_account or "")

    @staticmethod
    def _select_data(combo: QComboBox, value: object) -> None:
        """Select the combo item whose data equals ``value``."""
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    @staticmethod
    def _to_qdate(value: date) -> QDate:
        """Convert a python ``date`` to a ``QDate``."""
        return QDate(value.year, value.month, value.day)

    @staticmethod
    def _qdate_to_date(value: QDate) -> date:
        """Convert a ``QDate`` to a python ``date``."""
        return date(value.year(), value.month(), value.day())

    @classmethod
    def _set_optional_date(cls, check: QCheckBox, edit: QDateEdit, value: date | None) -> None:
        """Tick + set an optional date edit when ``value`` is present."""
        if value is None:
            check.setChecked(False)
            return
        check.setChecked(True)
        edit.setDate(cls._to_qdate(value))

    # -- save ---------------------------------------------------------------

    @staticmethod
    def _optional_date_value(check: QCheckBox, edit: QDateEdit) -> date | None:
        """Return the optional date's value, or ``None`` when unticked."""
        if not check.isChecked():
            return None
        qdate = edit.date()
        return date(qdate.year(), qdate.month(), qdate.day())

    def _build_model(self) -> Employee:
        """Build an :class:`Employee` from the current field values.

        Raises:
            ValidationError: If model validation fails.
            ValueError: If a money field (e.g. the required pay rate) is blank or
                malformed.
        """
        dob = self.dob_edit.date()
        return Employee(
            id=self._employee.id if self._employee else None,
            employee_number=self.employee_number_edit.text().strip(),
            first_name=self.first_name_edit.text().strip(),
            middle_name=text_or_none(self.middle_name_edit),
            last_name=self.last_name_edit.text().strip(),
            sin=self.sin_field.value(),
            date_of_birth=date(dob.year(), dob.month(), dob.day()),
            address_line1=text_or_none(self.address_line1_edit),
            address_line2=text_or_none(self.address_line2_edit),
            city=text_or_none(self.city_edit),
            province=text_or_none(self.province_edit),
            postal_code=text_or_none(self.postal_code_edit),
            country=self.country_edit.text().strip() or "CA",
            email=text_or_none(self.email_edit),
            phone=text_or_none(self.phone_edit),
            department=text_or_none(self.department_edit),
            province_of_employment=selected_province(self.province_of_employment_combo) or "",
            pay_period=int(self.pay_period_combo.currentData()),
            pay_rate=self.pay_rate_field.value(),
            pay_type=str(self.pay_type_combo.currentData()),
            td1_federal_claim_code=self.td1_federal_spin.value(),
            td1_provincial_claim_code=self.td1_provincial_spin.value(),
            additional_tax=self.additional_tax_field.value_or(Decimal("0")),
            rpp_default=self.rpp_default_field.value_or(Decimal("0")),
            group_rrsp_default=self.group_rrsp_default_field.value_or(Decimal("0")),
            charitable_donations_default=self.charitable_donations_default_field.value_or(
                Decimal("0")
            ),
            union_dues_default=self.union_dues_default_field.value_or(Decimal("0")),
            cpp_exempt_reason=str(self.cpp_exempt_reason_combo.currentData()),
            ei_exempt_reason=str(self.ei_exempt_reason_combo.currentData()),
            # The CPT30 effective date is meaningful (and model-permitted) only for a
            # CPT30 election; send None for every other reason.
            cpt30_effective_date=(
                self._qdate_to_date(self.cpt30_effective_date_edit.date())
                if self.cpp_exempt_reason_combo.currentData() == "cpt30_election"
                else None
            ),
            prescribed_zone_deduction=self.prescribed_zone_field.value_or(Decimal("0")),
            authorized_annual_deductions=self.authorized_annual_deductions_field.value_or(
                Decimal("0")
            ),
            on_dependants_count=self.on_dependants_spin.value(),
            on_disabled_dependants_count=self.on_disabled_dependants_spin.value(),
            no_income_tax=self.no_income_tax_check.isChecked(),
            multiple_employers=self.multiple_employers_check.isChecked(),
            dental_benefit_code=self.dental_benefit_combo.currentData(),
            employment_code=self.employment_code_combo.currentData(),
            hire_date=self._optional_date_value(self.hire_date_check, self.hire_date_edit),
            termination_date=self._optional_date_value(
                self.termination_date_check, self.termination_date_edit
            ),
            status=str(self.status_combo.currentData()),
            payment_method=str(self.payment_method_combo.currentData()),
            bank_institution=text_or_none(self.bank_institution_edit),
            bank_transit=text_or_none(self.bank_transit_edit),
            bank_account=text_or_none(self.bank_account_edit),
        )

    def saved_employee(self) -> Employee | None:
        """Return the persisted employee after a successful save, else ``None``."""
        return self._saved

    def _nudge_multiple_employers(self) -> None:
        """Nudge claim code 0 when 'more than one employer' is ticked (TD1).

        A data-entry aid only (no engine effect): an employee with a concurrent job
        who has claimed their personal amounts elsewhere must enter claim code 0 on
        this TD1. When the box is ticked but a claim code is non-zero, offer to set
        both to 0; the operator may decline and keep the entered codes.
        """
        if not self.multiple_employers_check.isChecked():
            return
        if self.td1_federal_spin.value() == 0 and self.td1_provincial_spin.value() == 0:
            return
        choice = QMessageBox.question(
            self,
            "More than one employer",
            "The TD1 rule for an employee with more than one employer is to claim "
            "code 0 on this form. Set both TD1 claim codes to 0 now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if choice == QMessageBox.StandardButton.Yes:
            self.td1_federal_spin.setValue(0)
            self.td1_provincial_spin.setValue(0)

    def _on_save(self) -> None:
        """Validate, persist (create or update), and accept — or report errors."""
        self._nudge_multiple_employers()
        try:
            employee = self._build_model()
        except (ValidationError, ValueError) as exc:
            message = format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
            QMessageBox.warning(
                self,
                "Invalid employee details",
                "Please correct the following:\n\n" + message,
            )
            return

        try:
            if self._employee is None:
                self._saved = create_employee(employee, db_path=self._db_path)
            else:
                self._saved = update_employee(employee, db_path=self._db_path)
        except Exception as exc:
            QMessageBox.warning(self, "Could not save employee", str(exc))
            return

        self.accept()
