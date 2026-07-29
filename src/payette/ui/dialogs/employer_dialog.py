# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The employer profile dialog.

A modal form for the single employer entity: legal/operating identity, CRA
business number and RP account, physical and mailing addresses, contact details,
remitter type, default province, the EFT originator fields, and the business kind
with the proprietor SIN(s) an unincorporated employer reports on the T4 Summary.
On open it loads
the current employer (if any); on save it builds a validated
:class:`~payette.models.employer.Employer` and upserts it via
:func:`payette.services.save_employer`, reporting any validation error inline.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.employer import UNINCORPORATED_KINDS, Employer
from payette.services import get_employer, save_employer
from payette.ui import help_text
from payette.ui.dialogs._form_helpers import (
    format_validation_error,
    province_combo,
    selected_province,
    set_province,
    size_form_dialog,
    text_or_none,
)
from payette.ui.widgets.sin_field import SinField

_logger = get_logger("payette.ui.employer_dialog")

# Employer-kind combo items: (display label, model value). A leading blank means
# "unspecified" so the operator makes an explicit choice — no silent default on
# kind. The two unincorporated kinds reveal the proprietor SIN fields (T4 Summary
# PPRTR_SIN).
_EMPLOYER_KIND_ITEMS: tuple[tuple[str, str | None], ...] = (
    ("—", None),
    ("Incorporated", "incorporated"),
    ("Sole proprietor", "sole_proprietor"),
    ("Partnership", "partnership"),
)


class EmployerDialog(QDialog):
    """Modal dialog to view and edit the single employer profile.

    The dialog owns one line edit / combo / spin box per employer field and
    exposes them as attributes so tests can drive entry directly. It performs no
    business logic: validation lives in the :class:`Employer` model and
    persistence in the service layer.
    """

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Build the form, load the current employer, and populate fields.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the load/save service calls.
                Defaults to the configured database.
        """
        super().__init__(parent)
        self._db_path = db_path
        self.setWindowTitle("Employer Profile")
        self.setModal(True)

        # --- Identity & remittance ---
        self.legal_name_edit = QLineEdit()
        self.operating_name_edit = QLineEdit()
        self.business_number_edit = QLineEdit()
        self.rp_account_edit = QLineEdit()
        self.remitter_type_edit = QLineEdit()
        self.rpp_dpsp_registration_number_edit = QLineEdit()
        self.rpp_dpsp_registration_number_edit.setToolTip(
            help_text.EMPLOYER["rpp_dpsp_registration_number"]
        )
        self.default_province_combo = province_combo()

        # --- Business kind & proprietor SIN(s) ---
        self.employer_kind_combo = QComboBox()
        for label, value in _EMPLOYER_KIND_ITEMS:
            self.employer_kind_combo.addItem(label, value)
        self.employer_kind_combo.setToolTip(help_text.EMPLOYER["employer_kind"])
        self.proprietor1_sin_field = SinField()
        self.proprietor1_sin_field.setToolTip(help_text.EMPLOYER["proprietor1_sin"])
        self.proprietor2_sin_field = SinField()
        self.proprietor2_sin_field.setToolTip(help_text.EMPLOYER["proprietor2_sin"])
        self.employer_kind_combo.currentIndexChanged.connect(self._update_proprietor_visibility)

        # --- Physical address ---
        self.address_line1_edit = QLineEdit()
        self.address_line2_edit = QLineEdit()
        self.city_edit = QLineEdit()
        self.province_edit = QLineEdit()
        self.postal_code_edit = QLineEdit()
        self.country_edit = QLineEdit()

        # --- Mailing address ---
        self.mailing_address_line1_edit = QLineEdit()
        self.mailing_address_line2_edit = QLineEdit()
        self.mailing_city_edit = QLineEdit()
        self.mailing_province_edit = QLineEdit()
        self.mailing_postal_code_edit = QLineEdit()
        self.mailing_country_edit = QLineEdit()

        # --- Contact ---
        self.contact_name_edit = QLineEdit()
        self.contact_email_edit = QLineEdit()
        self.contact_phone_edit = QLineEdit()

        # --- EFT originator ---
        self.eft_originator_id_edit = QLineEdit()
        self.eft_settlement_institution_edit = QLineEdit()
        self.eft_settlement_transit_edit = QLineEdit()
        self.eft_settlement_account_edit = QLineEdit()
        self.eft_originator_short_name_edit = QLineEdit()
        self.eft_originator_long_name_edit = QLineEdit()
        self.eft_file_creation_number_spin = QSpinBox()
        self.eft_file_creation_number_spin.setRange(1, 9999)

        self._apply_help_text()
        self._build_layout()
        self._load()
        self._update_proprietor_visibility()

    def _apply_help_text(self) -> None:
        """Attach field-level tooltips (and a couple of "What's This?" strings)."""
        self.legal_name_edit.setToolTip(help_text.EMPLOYER["legal_name"])
        self.operating_name_edit.setToolTip(help_text.EMPLOYER["operating_name"])
        self.business_number_edit.setToolTip(help_text.EMPLOYER["business_number"])
        self.rp_account_edit.setToolTip(help_text.EMPLOYER["rp_account"])
        self.remitter_type_edit.setToolTip(help_text.EMPLOYER["remitter_type"])
        self.remitter_type_edit.setWhatsThis(help_text.WHATS_THIS["employer.remitter_type"])
        self.default_province_combo.setToolTip(help_text.EMPLOYER["default_province"])
        self.address_line1_edit.setToolTip(help_text.EMPLOYER["address_line1"])
        self.address_line2_edit.setToolTip(help_text.EMPLOYER["address_line2"])
        self.city_edit.setToolTip(help_text.EMPLOYER["city"])
        self.province_edit.setToolTip(help_text.EMPLOYER["province"])
        self.postal_code_edit.setToolTip(help_text.EMPLOYER["postal_code"])
        self.country_edit.setToolTip(help_text.EMPLOYER["country"])
        self.mailing_address_line1_edit.setToolTip(help_text.EMPLOYER["mailing_address_line1"])
        self.mailing_address_line2_edit.setToolTip(help_text.EMPLOYER["mailing_address_line2"])
        self.mailing_city_edit.setToolTip(help_text.EMPLOYER["mailing_city"])
        self.mailing_province_edit.setToolTip(help_text.EMPLOYER["mailing_province"])
        self.mailing_postal_code_edit.setToolTip(help_text.EMPLOYER["mailing_postal_code"])
        self.mailing_country_edit.setToolTip(help_text.EMPLOYER["mailing_country"])
        self.contact_name_edit.setToolTip(help_text.EMPLOYER["contact_name"])
        self.contact_email_edit.setToolTip(help_text.EMPLOYER["contact_email"])
        self.contact_phone_edit.setToolTip(help_text.EMPLOYER["contact_phone"])
        self.eft_originator_id_edit.setToolTip(help_text.EMPLOYER["eft_originator_id"])
        self.eft_settlement_institution_edit.setToolTip(
            help_text.EMPLOYER["eft_settlement_institution"]
        )
        self.eft_settlement_transit_edit.setToolTip(help_text.EMPLOYER["eft_settlement_transit"])
        self.eft_settlement_account_edit.setToolTip(help_text.EMPLOYER["eft_settlement_account"])
        self.eft_originator_short_name_edit.setToolTip(
            help_text.EMPLOYER["eft_originator_short_name"]
        )
        self.eft_originator_long_name_edit.setToolTip(
            help_text.EMPLOYER["eft_originator_long_name"]
        )
        self.eft_file_creation_number_spin.setToolTip(
            help_text.EMPLOYER["eft_file_creation_number"]
        )

    def _update_proprietor_visibility(self) -> None:
        """Show the proprietor SIN group only for an unincorporated employer kind."""
        kind = self.employer_kind_combo.currentData()
        self._proprietor_group.setVisible(kind in UNINCORPORATED_KINDS)

    def _build_layout(self) -> None:
        """Assemble the grouped form inside a scroll area, plus the button box."""
        content = QWidget()
        outer = QVBoxLayout(content)

        # "&&" renders a literal ampersand — a single "&" would be read as a Qt
        # mnemonic and underline the next character.
        identity = QGroupBox("Identity && Remittance")
        identity_form = QFormLayout(identity)
        identity_form.addRow("Legal name *", self.legal_name_edit)
        identity_form.addRow("Operating name", self.operating_name_edit)
        identity_form.addRow("Business number (BN)", self.business_number_edit)
        identity_form.addRow("RP account", self.rp_account_edit)
        identity_form.addRow("Remitter type", self.remitter_type_edit)
        identity_form.addRow(
            "RPP/DPSP registration no. (box 50)", self.rpp_dpsp_registration_number_edit
        )
        identity_form.addRow("Default province", self.default_province_combo)
        identity_form.addRow("Business kind", self.employer_kind_combo)
        outer.addWidget(identity)

        # Proprietor SIN(s) — shown only for an unincorporated employer.
        self._proprietor_group = QGroupBox("Proprietor SIN(s) — Unincorporated")
        proprietor_form = QFormLayout(self._proprietor_group)
        proprietor_form.addRow("Proprietor 1 SIN", self.proprietor1_sin_field)
        proprietor_form.addRow("Proprietor 2 SIN (partnership)", self.proprietor2_sin_field)
        outer.addWidget(self._proprietor_group)

        physical = QGroupBox("Physical Address")
        physical_form = QFormLayout(physical)
        physical_form.addRow("Address line 1", self.address_line1_edit)
        physical_form.addRow("Address line 2", self.address_line2_edit)
        physical_form.addRow("City", self.city_edit)
        physical_form.addRow("Province", self.province_edit)
        physical_form.addRow("Postal code", self.postal_code_edit)
        physical_form.addRow("Country", self.country_edit)
        outer.addWidget(physical)

        mailing = QGroupBox("Mailing Address")
        mailing_form = QFormLayout(mailing)
        mailing_form.addRow("Address line 1", self.mailing_address_line1_edit)
        mailing_form.addRow("Address line 2", self.mailing_address_line2_edit)
        mailing_form.addRow("City", self.mailing_city_edit)
        mailing_form.addRow("Province", self.mailing_province_edit)
        mailing_form.addRow("Postal code", self.mailing_postal_code_edit)
        mailing_form.addRow("Country", self.mailing_country_edit)
        outer.addWidget(mailing)

        contact = QGroupBox("Contact")
        contact_form = QFormLayout(contact)
        contact_form.addRow("Contact name", self.contact_name_edit)
        contact_form.addRow("Email", self.contact_email_edit)
        contact_form.addRow("Phone", self.contact_phone_edit)
        outer.addWidget(contact)

        eft = QGroupBox("EFT Originator (CPA-005)")
        eft_form = QFormLayout(eft)
        eft_form.addRow("Originator ID", self.eft_originator_id_edit)
        eft_form.addRow("Settlement institution", self.eft_settlement_institution_edit)
        eft_form.addRow("Settlement transit", self.eft_settlement_transit_edit)
        eft_form.addRow("Settlement account", self.eft_settlement_account_edit)
        eft_form.addRow("Originator short name", self.eft_originator_short_name_edit)
        eft_form.addRow("Originator long name", self.eft_originator_long_name_edit)
        eft_form.addRow("File creation number", self.eft_file_creation_number_spin)
        outer.addWidget(eft)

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

    def _load(self) -> None:
        """Populate the form from the persisted employer, if one exists."""
        employer = get_employer(db_path=self._db_path)
        if employer is None:
            # Fresh install: sensible country defaults, everything else blank.
            self.country_edit.setText("CA")
            self.mailing_country_edit.setText("CA")
            return

        self.legal_name_edit.setText(employer.legal_name)
        self.operating_name_edit.setText(employer.operating_name or "")
        self.business_number_edit.setText(employer.business_number or "")
        self.rp_account_edit.setText(employer.rp_account or "")
        self.remitter_type_edit.setText(employer.remitter_type or "")
        self.rpp_dpsp_registration_number_edit.setText(employer.rpp_dpsp_registration_number or "")
        set_province(self.default_province_combo, employer.default_province)

        kind_index = self.employer_kind_combo.findData(employer.employer_kind)
        self.employer_kind_combo.setCurrentIndex(kind_index if kind_index >= 0 else 0)
        self.proprietor1_sin_field.setText(employer.proprietor1_sin or "")
        self.proprietor2_sin_field.setText(employer.proprietor2_sin or "")

        self.address_line1_edit.setText(employer.address_line1 or "")
        self.address_line2_edit.setText(employer.address_line2 or "")
        self.city_edit.setText(employer.city or "")
        self.province_edit.setText(employer.province or "")
        self.postal_code_edit.setText(employer.postal_code or "")
        self.country_edit.setText(employer.country)

        self.mailing_address_line1_edit.setText(employer.mailing_address_line1 or "")
        self.mailing_address_line2_edit.setText(employer.mailing_address_line2 or "")
        self.mailing_city_edit.setText(employer.mailing_city or "")
        self.mailing_province_edit.setText(employer.mailing_province or "")
        self.mailing_postal_code_edit.setText(employer.mailing_postal_code or "")
        self.mailing_country_edit.setText(employer.mailing_country)

        self.contact_name_edit.setText(employer.contact_name or "")
        self.contact_email_edit.setText(employer.contact_email or "")
        self.contact_phone_edit.setText(employer.contact_phone or "")

        self.eft_originator_id_edit.setText(employer.eft_originator_id or "")
        self.eft_settlement_institution_edit.setText(employer.eft_settlement_institution or "")
        self.eft_settlement_transit_edit.setText(employer.eft_settlement_transit or "")
        self.eft_settlement_account_edit.setText(employer.eft_settlement_account or "")
        self.eft_originator_short_name_edit.setText(employer.eft_originator_short_name or "")
        self.eft_originator_long_name_edit.setText(employer.eft_originator_long_name or "")
        self.eft_file_creation_number_spin.setValue(employer.eft_file_creation_number)

    def _build_model(self) -> Employer:
        """Build an :class:`Employer` from the current field values.

        Raises:
            ValidationError: If the field values fail model validation.
        """
        kind = self.employer_kind_combo.currentData()
        # Proprietor SIN(s) are meaningful only for an unincorporated employer;
        # for any other kind they are forced to None so a stray SIN is never
        # persisted. The model validates the SIN shape (value-free error).
        unincorporated = kind in UNINCORPORATED_KINDS
        proprietor1 = text_or_none(self.proprietor1_sin_field) if unincorporated else None
        proprietor2 = text_or_none(self.proprietor2_sin_field) if unincorporated else None
        return Employer(
            legal_name=self.legal_name_edit.text().strip(),
            operating_name=text_or_none(self.operating_name_edit),
            business_number=text_or_none(self.business_number_edit),
            rp_account=text_or_none(self.rp_account_edit),
            address_line1=text_or_none(self.address_line1_edit),
            address_line2=text_or_none(self.address_line2_edit),
            city=text_or_none(self.city_edit),
            province=text_or_none(self.province_edit),
            postal_code=text_or_none(self.postal_code_edit),
            country=self.country_edit.text().strip() or "CA",
            mailing_address_line1=text_or_none(self.mailing_address_line1_edit),
            mailing_address_line2=text_or_none(self.mailing_address_line2_edit),
            mailing_city=text_or_none(self.mailing_city_edit),
            mailing_province=text_or_none(self.mailing_province_edit),
            mailing_postal_code=text_or_none(self.mailing_postal_code_edit),
            mailing_country=self.mailing_country_edit.text().strip() or "CA",
            contact_name=text_or_none(self.contact_name_edit),
            contact_email=text_or_none(self.contact_email_edit),
            contact_phone=text_or_none(self.contact_phone_edit),
            remitter_type=text_or_none(self.remitter_type_edit),
            rpp_dpsp_registration_number=text_or_none(self.rpp_dpsp_registration_number_edit),
            default_province=selected_province(self.default_province_combo),
            eft_originator_id=text_or_none(self.eft_originator_id_edit),
            eft_settlement_institution=text_or_none(self.eft_settlement_institution_edit),
            eft_settlement_transit=text_or_none(self.eft_settlement_transit_edit),
            eft_settlement_account=text_or_none(self.eft_settlement_account_edit),
            eft_originator_short_name=text_or_none(self.eft_originator_short_name_edit),
            eft_originator_long_name=text_or_none(self.eft_originator_long_name_edit),
            eft_file_creation_number=self.eft_file_creation_number_spin.value(),
            employer_kind=kind,
            proprietor1_sin=proprietor1,
            proprietor2_sin=proprietor2,
        )

    def _on_save(self) -> None:
        """Validate, persist, and accept — or report validation errors inline."""
        try:
            employer = self._build_model()
        except ValidationError as exc:
            QMessageBox.warning(
                self,
                "Invalid employer details",
                "Please correct the following:\n\n" + format_validation_error(exc),
            )
            return

        save_employer(employer, db_path=self._db_path)
        self.accept()
