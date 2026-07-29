# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The application-settings dialog.

A modal, tabbed form:

* **General** — the operator payroll preferences held in ``app_settings``:
  default payment output, default bank file format, running cheque numbers, a
  convenience default province, and whether paystubs show YTD. Saved via
  :func:`payette.services.save_app_settings`.
* **Pay Schedule** — a per-frequency :class:`PayScheduleTab` of pay-schedule
  rules that pre-fill the *New Pay Run* dialog. Persisted directly through
  :mod:`payette.services.schedule_service` when Save is pressed.
* **Security** — present only when a :class:`~payette.security.VaultSession` is
  supplied: shows protection status, and offers change-password, key rotation,
  and the opt-in idle auto-lock preference.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path

from pydantic import ValidationError
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.settings import BANK_FORMATS, PAYMENT_DEFAULTS, AppSettings
from payette.security import AuthenticationError, VaultError, VaultSession, WeakPasswordError
from payette.services import load_app_settings, save_app_settings
from payette.ui import help_text
from payette.ui.dialogs._form_helpers import (
    format_validation_error,
    province_combo,
    selected_province,
    set_province,
)
from payette.ui.dialogs.schedule_tab import PayScheduleTab
from payette.ui.dialogs.vault_dialogs import password_strength_hint
from payette.ui.theme import (
    SELECTABLE_THEMES,
    SYSTEM_THEME,
    apply_theme,
    load_theme_name,
    save_theme_name,
)

_logger = get_logger("payette.ui.settings_dialog")

# Proper-cased display labels for the payment-default and bank-format combos.
# Keyed by the stored value from
# ``payette.models.settings`` so the combo data (and everything persisted) is
# unchanged; only the shown text is cleaned up. A missing key falls back to the
# raw value, so a new option is never hidden if a label is forgotten.
_PAYMENT_DEFAULT_LABELS: dict[str, str] = {
    "ask": "Ask each pay run",
    "eft": "EFT",
    "cheque": "Cheque",
    "both": "Both (EFT + cheque)",
    "none": "None",
}
_BANK_FORMAT_LABELS: dict[str, str] = {
    "cpa005": "CPA-005 (standard 1464-byte)",
    "cpa005-td": "CPA-005 — TD (80-byte)",
}

# Upper bound for the cheque-number spin boxes — generous headroom for a running
# sequence; a cheque number is a positive integer with no natural small cap.
_MAX_CHEQUE_NUMBER = 9_999_999

# QSettings key for the opt-in idle auto-lock timeout (minutes; 0 disables it).
# Kept in sync with ``payette.ui.main_window.IDLE_LOCK_SETTING``.
IDLE_LOCK_SETTING = "security/idle_lock_minutes"
_MAX_IDLE_MINUTES = 240


def _app_settings() -> QSettings:
    """Return a QSettings bound to Payette's fixed scope.

    Using an explicit organization/application scope (rather than the process
    default) keeps the idle-lock preference deterministic regardless of who
    created the QApplication — matching :mod:`payette.ui.main_window`.
    """
    return QSettings("Payette", "Payette")


class SettingsDialog(QDialog):
    """Modal, tabbed dialog to view and edit operator + security settings."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
        session: VaultSession | None = None,
    ) -> None:
        """Build the form and populate it from the persisted settings.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the load/save service calls.
                Defaults to the configured (open) database.
            session: The vault session; when supplied a **Security** tab is added.
        """
        super().__init__(parent)
        self._db_path = db_path
        self._session = session
        self.setWindowTitle("Application Settings")
        self.setModal(True)

        self.payment_default_combo = QComboBox()
        for value in PAYMENT_DEFAULTS:
            self.payment_default_combo.addItem(_PAYMENT_DEFAULT_LABELS.get(value, value), value)

        self.default_bank_format_combo = QComboBox()
        for value in BANK_FORMATS:
            self.default_bank_format_combo.addItem(_BANK_FORMAT_LABELS.get(value, value), value)

        self.cheque_start_number_spin = QSpinBox()
        self.cheque_start_number_spin.setRange(1, _MAX_CHEQUE_NUMBER)
        self.next_cheque_number_spin = QSpinBox()
        self.next_cheque_number_spin.setRange(1, _MAX_CHEQUE_NUMBER)

        self.default_province_combo = province_combo()
        self.paystub_show_ytd_check = QCheckBox("Show year-to-date figures on paystubs")

        # Theme / Appearance. Backed by QSettings (not app_settings), so the
        # choice applies even while the vault is locked. Changing it applies
        # live; Cancel restores the theme active when the dialog opened.
        self.theme_combo = QComboBox()
        for name in SELECTABLE_THEMES:
            label = "System (follow Windows)" if name == SYSTEM_THEME else name
            self.theme_combo.addItem(label, name)
        self.theme_combo.setToolTip(help_text.SETTINGS["theme"])
        self._initial_theme_name = load_theme_name()
        self.theme_combo.currentIndexChanged.connect(self._on_theme_preview)

        # Quebec health-services fund (FSS) employer-contribution rate — a percent
        # (e.g. 1.65), left blank when unset. Operator-configured: Revenu Québec
        # issues the rate, so the app never derives it.
        self.fss_rate_field = QLineEdit()
        self.fss_rate_field.setPlaceholderText("e.g. 1.65 (leave blank if unset)")

        # Fillable-form templates folder: where the operator keeps the
        # official CRA T4 / T4 Summary and Revenu Québec RL-1 fillable PDFs the
        # year-end PDFs are filled from. Blank ⇒ the default
        # %APPDATA%\Payette\form_templates; a form that is absent renders as a facsimile.
        self.form_templates_dir_field = QLineEdit()
        self.form_templates_dir_field.setPlaceholderText(
            "Default: %APPDATA%\\Payette\\form_templates (leave blank to use it)"
        )
        self.form_templates_browse_button = QPushButton("Browse…")
        self.form_templates_browse_button.clicked.connect(self._on_browse_templates)

        self.payment_default_combo.setToolTip(help_text.SETTINGS["payment_default"])
        self.default_bank_format_combo.setToolTip(help_text.SETTINGS["default_bank_format"])
        self.cheque_start_number_spin.setToolTip(help_text.SETTINGS["cheque_start_number"])
        self.next_cheque_number_spin.setToolTip(help_text.SETTINGS["next_cheque_number"])
        self.default_province_combo.setToolTip(help_text.SETTINGS["default_province"])
        self.paystub_show_ytd_check.setToolTip(help_text.SETTINGS["paystub_show_ytd"])
        self.fss_rate_field.setToolTip(help_text.SETTINGS["fss_rate"])
        self.form_templates_dir_field.setToolTip(help_text.SETTINGS["form_templates_dir"])

        self._build_layout()
        self._load()

    def _build_general_tab(self) -> QWidget:
        """Return the General settings tab widget."""
        form = QFormLayout()
        form.addRow("Payment default", self.payment_default_combo)
        form.addRow("Default bank format", self.default_bank_format_combo)
        form.addRow("Cheque start number", self.cheque_start_number_spin)
        form.addRow("Next cheque number", self.next_cheque_number_spin)
        form.addRow("Default province", self.default_province_combo)
        form.addRow("", self.paystub_show_ytd_check)
        form.addRow("Quebec FSS rate (%)", self.fss_rate_field)
        templates_row = QHBoxLayout()
        templates_row.addWidget(self.form_templates_dir_field)
        templates_row.addWidget(self.form_templates_browse_button)
        templates_widget = QWidget()
        templates_widget.setLayout(templates_row)
        form.addRow("Fillable-form templates", templates_widget)
        form.addRow("Theme / Appearance", self.theme_combo)
        tab = QWidget()
        tab.setLayout(form)
        return tab

    def _on_browse_templates(self) -> None:
        """Pick the operator's fillable-form-templates folder."""
        start = self.form_templates_dir_field.text().strip()
        chosen = QFileDialog.getExistingDirectory(
            self, "Select the fillable-form templates folder", start
        )
        if chosen:
            self.form_templates_dir_field.setText(chosen)

    def _build_security_tab(self) -> QWidget:
        """Return the Security tab widget."""
        assert self._session is not None
        layout = QVBoxLayout()

        status = QGroupBox("Protection status")
        status_form = QFormLayout()
        params = self._session.kdf_params()
        kdf_text = (
            f"Argon2id (mem {params.memory_cost // 1024} MiB, iterations "
            f"{params.time_cost}, lanes {params.parallelism})"
            if params is not None
            else "—"
        )
        status_form.addRow(
            "Status", QLabel("Unlocked" if self._session.is_unlocked() else "Locked")
        )
        status_form.addRow("Vault file", QLabel(str(self._session.vault_path)))
        status_form.addRow("Key protection", QLabel(kdf_text))
        status.setLayout(status_form)
        layout.addWidget(status)

        # Change password.
        change_box = QGroupBox("Change master password")
        change_form = QFormLayout()
        self.current_password_field = QLineEdit()
        self.current_password_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.current_password_field.setToolTip(help_text.SETTINGS["current_password"])
        self.new_password_field = QLineEdit()
        self.new_password_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.new_password_field.setToolTip(help_text.SETTINGS["new_password"])
        self.confirm_password_field = QLineEdit()
        self.confirm_password_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_password_field.setToolTip(help_text.SETTINGS["confirm_password"])
        self._password_strength = QLabel("")
        self.new_password_field.textChanged.connect(
            lambda text: self._password_strength.setText(password_strength_hint(text))
        )
        change_form.addRow("Current password", self.current_password_field)
        change_form.addRow("New password", self.new_password_field)
        change_form.addRow("Confirm new", self.confirm_password_field)
        change_form.addRow("", self._password_strength)
        self.change_password_button = QPushButton("Change Password")
        self.change_password_button.clicked.connect(self._on_change_password)
        change_form.addRow("", self.change_password_button)
        change_box.setLayout(change_form)
        layout.addWidget(change_box)

        # Key rotation.
        rotate_box = QGroupBox("Advanced")
        rotate_layout = QVBoxLayout()
        rotate_layout.addWidget(
            QLabel(
                "Rotate the encryption key if you suspect the key or an old copy of "
                "the file may be compromised. Changing the password alone does not "
                "protect copies made earlier."
            )
        )
        self.rotate_key_button = QPushButton("Rotate Encryption Key…")
        self.rotate_key_button.clicked.connect(self._on_rotate_key)
        rotate_layout.addWidget(self.rotate_key_button)
        rotate_box.setLayout(rotate_layout)
        layout.addWidget(rotate_box)

        # Idle auto-lock.
        idle_box = QGroupBox("Idle auto-lock")
        idle_form = QFormLayout()
        self.idle_lock_check = QCheckBox("Lock the database after a period of inactivity")
        self.idle_lock_check.setToolTip(help_text.SETTINGS["idle_lock"])
        self.idle_lock_minutes_spin = QSpinBox()
        self.idle_lock_minutes_spin.setRange(1, _MAX_IDLE_MINUTES)
        self.idle_lock_minutes_spin.setSuffix(" minutes")
        self.idle_lock_minutes_spin.setToolTip(help_text.SETTINGS["idle_lock_minutes"])
        idle_form.addRow("", self.idle_lock_check)
        idle_form.addRow("Timeout", self.idle_lock_minutes_spin)
        idle_box.setLayout(idle_form)
        layout.addWidget(idle_box)

        layout.addStretch(1)
        tab = QWidget()
        tab.setLayout(layout)
        return tab

    def _build_layout(self) -> None:
        """Assemble the tabbed form and the Save/Cancel button box."""
        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_general_tab(), "General")
        self.schedule_tab = PayScheduleTab(db_path=self._db_path)
        self._tabs.addTab(self.schedule_tab, "Pay Schedule")
        if self._session is not None:
            self._tabs.addTab(self._build_security_tab(), "Security")

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.accepted.connect(self._on_save)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self._tabs)
        layout.addWidget(self._buttons)

    def _load(self) -> None:
        """Populate the form from the persisted (or default) settings."""
        settings = load_app_settings(db_path=self._db_path)
        self._select_data(self.payment_default_combo, settings.payment_default)
        self._select_data(self.default_bank_format_combo, settings.default_bank_format)
        self.cheque_start_number_spin.setValue(settings.cheque_start_number)
        self.next_cheque_number_spin.setValue(settings.next_cheque_number)
        set_province(self.default_province_combo, settings.default_province)
        self.paystub_show_ytd_check.setChecked(settings.paystub_show_ytd)
        self.fss_rate_field.setText("" if settings.fss_rate is None else str(settings.fss_rate))
        self.form_templates_dir_field.setText(settings.form_templates_dir or "")
        self._select_data(self.theme_combo, self._initial_theme_name)
        if self._session is not None:
            self._load_idle_lock()

    def _on_theme_preview(self) -> None:
        """Apply the selected theme live so the operator sees it immediately."""
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, str(self.theme_combo.currentData()))

    def _restore_initial_theme(self) -> None:
        """Re-apply the theme that was active when the dialog opened (Cancel path)."""
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, self._initial_theme_name)

    def reject(self) -> None:
        """Cancel: discard the live theme preview before closing.

        This also covers closing via the window chrome (the ✕ / Escape), because
        :class:`QDialog`'s default ``closeEvent`` routes through ``reject``.
        """
        self._restore_initial_theme()
        super().reject()

    def _load_idle_lock(self) -> None:
        """Populate the idle auto-lock controls from QSettings."""
        raw = _app_settings().value(IDLE_LOCK_SETTING, 0)
        try:
            minutes = max(0, int(str(raw)))  # QSettings.value returns object.
        except (TypeError, ValueError):
            minutes = 0
        self.idle_lock_check.setChecked(minutes > 0)
        self.idle_lock_minutes_spin.setValue(minutes if minutes > 0 else 10)

    def _save_idle_lock(self) -> None:
        """Persist the idle auto-lock preference to QSettings."""
        minutes = self.idle_lock_minutes_spin.value() if self.idle_lock_check.isChecked() else 0
        settings = _app_settings()
        settings.setValue(IDLE_LOCK_SETTING, minutes)
        settings.sync()

    @staticmethod
    def _select_data(combo: QComboBox, value: object) -> None:
        """Select the combo item whose data equals ``value``."""
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _build_model(self) -> AppSettings:
        """Build an :class:`AppSettings` from the current field values.

        Raises:
            ValidationError: If model validation fails.
            ValueError: If the FSS rate field is not a valid decimal.
        """
        return AppSettings(
            payment_default=str(self.payment_default_combo.currentData()),
            default_bank_format=str(self.default_bank_format_combo.currentData()),
            cheque_start_number=self.cheque_start_number_spin.value(),
            next_cheque_number=self.next_cheque_number_spin.value(),
            default_province=selected_province(self.default_province_combo),
            paystub_show_ytd=self.paystub_show_ytd_check.isChecked(),
            fss_rate=self._fss_rate_value(),
            form_templates_dir=self.form_templates_dir_field.text().strip() or None,
        )

    def _fss_rate_value(self) -> Decimal | None:
        """Parse the FSS rate field into a Decimal percent, or ``None`` if blank.

        Raises:
            ValueError: If the field holds a non-decimal value.
        """
        text = self.fss_rate_field.text().strip()
        if not text:
            return None
        try:
            return Decimal(text)
        except InvalidOperation as exc:
            raise ValueError("Quebec FSS rate must be a number (percent), e.g. 1.65") from exc

    def _on_save(self) -> None:
        """Validate, persist, and accept — or report validation errors inline."""
        try:
            settings = self._build_model()
        except ValidationError as exc:
            QMessageBox.warning(
                self,
                "Invalid settings",
                "Please correct the following:\n\n" + format_validation_error(exc),
            )
            return
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid settings", str(exc))
            return

        try:
            self.schedule_tab.save()
        except (ValidationError, ValueError) as exc:
            message = format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
            QMessageBox.warning(
                self,
                "Invalid pay schedule",
                "Please correct the following:\n\n" + message,
            )
            return

        save_app_settings(settings, db_path=self._db_path)
        save_theme_name(str(self.theme_combo.currentData()))
        # The chosen theme is now the baseline; keep it if the dialog is reopened.
        self._initial_theme_name = str(self.theme_combo.currentData())
        if self._session is not None:
            self._save_idle_lock()
        self.accept()

    # --- Security tab actions ---------------------------------------------
    def _on_change_password(self) -> None:
        """Change the master password from the Security tab."""
        assert self._session is not None
        if self.new_password_field.text() != self.confirm_password_field.text():
            QMessageBox.warning(self, "Change Password", "The new passwords do not match.")
            return
        try:
            self._session.change_password(
                self.current_password_field.text(), self.new_password_field.text()
            )
        except AuthenticationError:
            QMessageBox.warning(self, "Change Password", "The current password is incorrect.")
            return
        except WeakPasswordError as exc:
            QMessageBox.warning(self, "Change Password", str(exc))
            return
        except VaultError as exc:
            _logger.error("change_password_failed", error_type=type(exc).__name__)
            QMessageBox.warning(self, "Change Password", str(exc))
            return
        for field in (
            self.current_password_field,
            self.new_password_field,
            self.confirm_password_field,
        ):
            field.clear()
        QMessageBox.information(self, "Change Password", "Master password changed.")

    def _on_rotate_key(self) -> None:
        """Rotate the encryption key (new DEK) after confirming the password."""
        assert self._session is not None
        password, ok = QInputDialog.getText(
            self,
            "Rotate Encryption Key",
            "Enter the current master password to rotate the key:",
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return
        try:
            self._session.rotate_key(password)
        except AuthenticationError:
            QMessageBox.warning(self, "Rotate Encryption Key", "The password is incorrect.")
            return
        except VaultError as exc:
            _logger.error("rotate_key_failed", error_type=type(exc).__name__)
            QMessageBox.warning(self, "Rotate Encryption Key", str(exc))
            return
        QMessageBox.information(self, "Rotate Encryption Key", "Encryption key rotated.")
