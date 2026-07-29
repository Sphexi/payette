# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Per-employee taxable-benefit entry dialog.

A small modal surface that edits the list of taxable benefits attached to one
employee's native pay-run line. Each row pairs a benefit-type dropdown — limited
to the two shipped :class:`~payette.models.benefit.BenefitType` values (decision
#C: automobile, housing/board & lodging; no silent defaults) shown by their
:data:`~payette.models.benefit.BENEFIT_SPECS` label — with a Decimal-safe amount
field. *Add* appends a row, *Remove* drops one, and *OK* returns the collected
:class:`~payette.models.benefit.BenefitInput` list.

The dialog is thin: it only collects the operator's benefit *inputs* (type +
taxable value the operator computed per T4130 — Payette collects, it does not
invent the standby-charge formula). The CRA treatment (Other Information code,
box-14/CPP/EI folding) is resolved downstream in :mod:`payette.services.payruns`
at line build, not here.
"""

from __future__ import annotations

from pydantic import ValidationError
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from payette.models.benefit import BENEFIT_SPECS, BenefitInput, BenefitType
from payette.ui import help_text
from payette.ui.dialogs._form_helpers import format_validation_error
from payette.ui.widgets import MoneyField


class _BenefitRow:
    """One editable ``(type, amount, remove)`` row inside the dialog.

    Holds the row's widgets and the container widget added to the dialog's row
    layout. The benefit type is stored as combo item *data* (the
    :class:`~payette.models.benefit.BenefitType`); the amount is a
    :class:`~payette.ui.widgets.MoneyField`.
    """

    def __init__(self, dialog: BenefitEntryDialog, benefit: BenefitInput | None = None) -> None:
        """Build the row widgets, optionally seeded from an existing benefit.

        Args:
            dialog: The owning :class:`BenefitEntryDialog` (its Remove button
                calls back to drop this row).
            benefit: An existing benefit to pre-fill, or ``None`` for a blank row.
        """
        self.type_combo = QComboBox()
        for benefit_type in BenefitType:
            self.type_combo.addItem(BENEFIT_SPECS[benefit_type].label, benefit_type)
        self.type_combo.setToolTip(help_text.BENEFIT["type"])

        self.amount_field = MoneyField()
        self.amount_field.setToolTip(help_text.BENEFIT["amount"])
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(lambda: dialog.remove_row(self))

        self.container = QWidget()
        layout = QHBoxLayout(self.container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.type_combo, 1)
        layout.addWidget(self.amount_field)
        layout.addWidget(self.remove_button)

        if benefit is not None:
            index = self.type_combo.findData(benefit.benefit_type)
            if index >= 0:
                self.type_combo.setCurrentIndex(index)
            self.amount_field.set_value(benefit.amount)

    def benefit_type(self) -> BenefitType:
        """Return the row's selected :class:`~payette.models.benefit.BenefitType`."""
        return BenefitType(self.type_combo.currentData())

    def is_blank(self) -> bool:
        """Return whether the amount field is empty (a not-yet-filled row to skip)."""
        return self.amount_field.text().strip() == ""


class BenefitEntryDialog(QDialog):
    """Modal dialog to edit one employee's list of taxable benefits.

    Pass the employee's current benefits to seed the rows; call :meth:`benefits`
    after the dialog is accepted to read the edited list. On *OK* each non-blank
    row is validated (amount ≥ 0 via :class:`~payette.models.benefit.BenefitInput`)
    and a negative or malformed amount is reported inline without closing the
    dialog; *Cancel* leaves the returned list empty (the caller keeps the prior
    benefits).
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        benefits: list[BenefitInput] | None = None,
    ) -> None:
        """Build the row list and buttons, seeded from ``benefits``.

        Args:
            parent: Optional parent widget.
            benefits: The employee's existing benefits to pre-fill, or ``None``.
        """
        super().__init__(parent)
        self.setWindowTitle("Taxable Benefits")
        self.setModal(True)
        self.resize(560, 320)

        self._rows: list[_BenefitRow] = []
        self._result: list[BenefitInput] = []

        intro = QLabel(
            "Enter each taxable benefit's value for this pay period (you compute the "
            "value per CRA T4130). Automobile and housing/board & lodging are non-cash "
            "benefits: they raise the tax/CPP/EI withheld but are not paid in cash."
        )
        intro.setWordWrap(True)

        self._rows_container = QWidget()
        self._rows_layout = QVBoxLayout(self._rows_container)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)

        self.add_button = QPushButton("Add Benefit")
        self.add_button.clicked.connect(lambda: self.add_benefit_row())
        add_row = QHBoxLayout()
        add_row.addWidget(self.add_button)
        add_row.addStretch(1)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self._buttons.accepted.connect(self._on_accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(self._rows_container)
        layout.addLayout(add_row)
        layout.addStretch(1)
        layout.addWidget(self._buttons)

        for benefit in benefits or []:
            self.add_benefit_row(benefit)

    def add_benefit_row(self, benefit: BenefitInput | None = None) -> _BenefitRow:
        """Append a new benefit row, optionally seeded from ``benefit``.

        Args:
            benefit: An existing benefit to pre-fill, or ``None`` for a blank row.

        Returns:
            The created :class:`_BenefitRow`.
        """
        row = _BenefitRow(self, benefit)
        self._rows.append(row)
        self._rows_layout.addWidget(row.container)
        return row

    def remove_row(self, row: _BenefitRow) -> None:
        """Remove ``row`` from the dialog and destroy its widgets.

        Args:
            row: The row to drop (a no-op if it is not present).
        """
        if row not in self._rows:
            return
        self._rows.remove(row)
        self._rows_layout.removeWidget(row.container)
        row.container.deleteLater()

    def benefits(self) -> list[BenefitInput]:
        """Return the benefits collected on the last successful *OK*.

        Returns:
            The edited :class:`~payette.models.benefit.BenefitInput` list; empty if
            the dialog was cancelled or no benefits were entered.
        """
        return self._result

    def _on_accept(self) -> None:
        """Validate every non-blank row and accept, or report the first error.

        Blank rows (no amount typed) are skipped. A negative or malformed amount is
        surfaced inline (the message carries no value) and the dialog stays open so
        the operator can fix it.
        """
        collected: list[BenefitInput] = []
        for position, row in enumerate(self._rows, start=1):
            if row.is_blank():
                continue
            try:
                amount = row.amount_field.value()
                collected.append(BenefitInput(benefit_type=row.benefit_type(), amount=amount))
            except ValidationError as exc:
                self._warn(position, format_validation_error(exc))
                return
            except ValueError as exc:
                self._warn(position, str(exc))
                return
        self._result = collected
        self.accept()

    def _warn(self, position: int, message: str) -> None:
        """Show an inline warning naming the offending row (no PII in the text)."""
        QMessageBox.warning(
            self,
            "Invalid benefit",
            f"Benefit row {position} could not be saved:\n\n{message}",
        )
