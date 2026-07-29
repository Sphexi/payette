# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Unlock and first-run "set up protection" dialogs.

These are the operator-facing gate for the encrypted vault:

* :class:`SetupProtectionDialog` — shown the first time *File → Open Database…* is
  used and no vault exists yet. Collects and confirms a master password, shows a
  live strength hint, warns that there is no password recovery, and creates the
  vault via :meth:`payette.security.VaultSession.create`.
* :class:`UnlockDialog` — the ordinary unlock prompt. Attempts
  :meth:`payette.security.VaultSession.open` and stays open with an inline error on
  a wrong password, so the operator can retry without re-launching.

Both accept only on success, so the caller can treat an accepted dialog as "the
vault is now unlocked".
"""

from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.security import (
    MIN_PASSWORD_LENGTH,
    AuthenticationError,
    OpenOutcome,
    VaultError,
    VaultSession,
    WeakPasswordError,
)
from payette.ui import help_text
from payette.ui.theme import mark_error_label

_logger = get_logger("payette.ui.vault_dialogs")


def password_strength_hint(password: str) -> str:
    """Return a short, non-authoritative strength hint for the setup UI.

    The authoritative gate is :func:`payette.security.validate_password_strength`;
    this is only a friendly cue shown as the operator types.

    Args:
        password: The password entered so far.

    Returns:
        A short human-readable hint.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Too short — use at least {MIN_PASSWORD_LENGTH} characters."
    classes = sum(
        (
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        )
    )
    if len(password) >= 20 or classes >= 3:
        return "Strong."
    return "OK — a longer passphrase of several words is stronger."


class SetupProtectionDialog(QDialog):
    """First-run dialog: choose and confirm the master password, create the vault."""

    def __init__(self, session: VaultSession, parent: QWidget | None = None) -> None:
        """Build the setup form.

        Args:
            session: The (locked) vault session to create the vault on.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self._session = session
        self.setWindowTitle("Set Up Database Protection")
        self.setModal(True)

        self.password_field = QLineEdit()
        self.password_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_field.setToolTip(help_text.VAULT["setup_password"])
        self.confirm_field = QLineEdit()
        self.confirm_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.confirm_field.setToolTip(help_text.VAULT["setup_confirm"])
        self._strength_label = QLabel("")
        self._error_label = QLabel("")
        self._error_label.setWordWrap(True)
        mark_error_label(self._error_label)

        self.password_field.textChanged.connect(self._on_password_changed)
        self._build_layout()

    def _build_layout(self) -> None:
        """Assemble the form, the warning, and the button box."""
        intro = QLabel(
            "Choose a master password to protect the payroll database. It encrypts "
            "the database file so it can only be opened with this password — on this "
            "computer or any other.\n\n"
            "There is NO password recovery. If you forget it, the data cannot be "
            "opened. Keep a written copy somewhere safe."
        )
        intro.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Master password", self.password_field)
        form.addRow("Confirm password", self.confirm_field)
        form.addRow("", self._strength_label)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Create")
        self._buttons.accepted.connect(self._on_create)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addLayout(form)
        layout.addWidget(self._error_label)
        layout.addWidget(self._buttons)

    def _on_password_changed(self, text: str) -> None:
        """Update the live strength hint."""
        self._strength_label.setText(password_strength_hint(text))

    def _on_create(self) -> None:
        """Validate the fields and create the vault, or show an inline error."""
        password = self.password_field.text()
        if password != self.confirm_field.text():
            self._error_label.setText("The passwords do not match.")
            return
        try:
            self._session.create(password)
        except WeakPasswordError as exc:
            self._error_label.setText(str(exc))
            return
        except VaultError as exc:
            _logger.error("vault_setup_failed", error_type=type(exc).__name__)
            self._error_label.setText(str(exc))
            return
        self.accept()


class UnlockDialog(QDialog):
    """Ordinary unlock prompt: attempts to open the vault, retrying on wrong password."""

    def __init__(self, session: VaultSession, parent: QWidget | None = None) -> None:
        """Build the unlock form.

        Args:
            session: The (locked) vault session to open.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self._session = session
        self._outcome: OpenOutcome | None = None
        self.setWindowTitle("Open Database")
        self.setModal(True)

        self.password_field = QLineEdit()
        self.password_field.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_field.setToolTip(help_text.VAULT["unlock_password"])
        self._error_label = QLabel("")
        self._error_label.setWordWrap(True)
        mark_error_label(self._error_label)

        self._build_layout()

    def _build_layout(self) -> None:
        """Assemble the form and button box."""
        form = QFormLayout()
        form.addRow("Master password", self.password_field)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Unlock")
        self._buttons.accepted.connect(self._on_unlock)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Enter the master password to open the payroll database."))
        layout.addLayout(form)
        layout.addWidget(self._error_label)
        layout.addWidget(self._buttons)

    @property
    def outcome(self) -> OpenOutcome | None:
        """The successful open outcome (e.g. whether a crash-orphan was recovered)."""
        return self._outcome

    def _on_unlock(self) -> None:
        """Attempt to unlock; stay open with an inline error on failure."""
        password = self.password_field.text()
        try:
            self._outcome = self._session.open(password)
        except AuthenticationError:
            self._error_label.setText("Incorrect password. Please try again.")
            self.password_field.clear()
            self.password_field.setFocus()
            return
        except VaultError as exc:
            _logger.error("vault_open_failed", error_type=type(exc).__name__)
            self._error_label.setText(str(exc))
            return
        self.accept()
