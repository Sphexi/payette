# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The finalize-time payment-output prompt.

When a native pay run is finalized, the operator is asked which output to
produce — paystubs, a cheque register (optionally with printable cheques), and/or
an EFT file (CPA-005) — pre-filled from ``app_settings.payment_default`` but
always overridable. The app only ever *writes files* the operator submits or
prints; it never moves money.

This dialog collects the selection only; the caller
(:mod:`payette.ui.dialogs.pay_run_dialog`) drives the save dialogs and
worker-thread generation for the chosen artifacts.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from payette.ui import help_text

# The payment-default values that pre-check the cheque-register box.
_CHEQUE_DEFAULTS = frozenset({"cheque", "both"})
# The payment-default values that pre-check the EFT-file box.
_EFT_DEFAULTS = frozenset({"eft", "both"})


class PaymentSelection(BaseModel):
    """The operator's chosen payment outputs from the finalize prompt.

    Frozen.

    Attributes:
        paystubs: Generate the paystub set (PDF).
        cheque_register: Generate the cheque register (PDF).
        printable_cheques: Also render printable cheques (implies the register).
        eft: Generate the EFT file (CPA-005).
    """

    model_config = ConfigDict(frozen=True)

    paystubs: bool = False
    cheque_register: bool = False
    printable_cheques: bool = False
    eft: bool = False

    @property
    def any_selected(self) -> bool:
        """Whether any output was chosen."""
        return self.paystubs or self.cheque_register or self.printable_cheques or self.eft


class PaymentPromptDialog(QDialog):
    """Modal prompt asking which payment outputs to produce for a run."""

    def __init__(
        self,
        payment_default: str,
        *,
        parent: QWidget | None = None,
    ) -> None:
        """Build the prompt, pre-checking boxes from ``payment_default``.

        Args:
            payment_default: The operator's ``app_settings.payment_default``
                (``ask``/``eft``/``cheque``/``both``/``none``); drives the initial
                check state.
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.setWindowTitle("Generate Payment Output")
        self.setModal(True)

        want_cheque = payment_default in _CHEQUE_DEFAULTS
        want_eft = payment_default in _EFT_DEFAULTS
        # Paystubs are wanted in the common case; only "none" starts them off.
        want_paystubs = payment_default != "none"

        self.paystubs_check = QCheckBox("Paystubs (PDF, one page per employee)")
        self.paystubs_check.setChecked(want_paystubs)
        self.paystubs_check.setToolTip(help_text.PAYMENT_PROMPT["paystubs"])

        self.cheque_register_check = QCheckBox("Cheque register (PDF)")
        self.cheque_register_check.setChecked(want_cheque)
        self.cheque_register_check.setToolTip(help_text.PAYMENT_PROMPT["cheque_register"])

        self.printable_cheques_check = QCheckBox("Also render printable cheques")
        self.printable_cheques_check.setChecked(False)
        self.printable_cheques_check.setEnabled(want_cheque)
        self.printable_cheques_check.setToolTip(help_text.PAYMENT_PROMPT["printable_cheques"])
        self.cheque_register_check.toggled.connect(self._on_cheque_register_toggled)

        self.eft_check = QCheckBox("EFT file (CPA-005 direct deposit)")
        self.eft_check.setChecked(want_eft)
        self.eft_check.setToolTip(help_text.PAYMENT_PROMPT["eft"])

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Pay run finalized. Choose the output to generate:"))

        paystub_group = QGroupBox("Statements")
        paystub_layout = QVBoxLayout(paystub_group)
        paystub_layout.addWidget(self.paystubs_check)
        layout.addWidget(paystub_group)

        payment_group = QGroupBox("Payment output")
        payment_layout = QVBoxLayout(payment_group)
        payment_layout.addWidget(self.cheque_register_check)
        payment_layout.addWidget(self.printable_cheques_check)
        payment_layout.addWidget(self.eft_check)
        layout.addWidget(payment_group)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

    def _on_cheque_register_toggled(self, checked: bool) -> None:
        """Enable printable cheques only when the register is selected."""
        self.printable_cheques_check.setEnabled(checked)
        if not checked:
            self.printable_cheques_check.setChecked(False)

    def selection(self) -> PaymentSelection:
        """Return the operator's current selection.

        Selecting printable cheques implies the register (the cheques and the
        register share the same assembled data), so that is normalised here.

        Returns:
            The chosen :class:`PaymentSelection`.
        """
        printable = self.printable_cheques_check.isChecked()
        return PaymentSelection(
            paystubs=self.paystubs_check.isChecked(),
            cheque_register=self.cheque_register_check.isChecked() or printable,
            printable_cheques=printable,
            eft=self.eft_check.isChecked(),
        )
