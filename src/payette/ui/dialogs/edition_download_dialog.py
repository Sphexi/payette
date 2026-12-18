# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The edition-selection dialog shared by CRA CSV download and repo fetch.

The caller supplies the editions to offer: the signed published catalogue for a
repo fetch, or the editions whose residue ships with the app for a CSV download.
An edition's effective start is a fixed property of the edition, shown read-only.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from payette.engine.edition_index import EditionOffer
from payette.ui import help_text


class EditionDownloadDialog(QDialog):
    """Modal dialog to choose a CRA rate-data edition to download."""

    def __init__(
        self,
        *,
        editions: Sequence[EditionOffer],
        parent: QWidget | None = None,
        title: str = "Download CRA Edition",
        intro: str | None = None,
        accept_text: str = "Download",
    ) -> None:
        """Build the dialog offering ``editions`` (at least one).

        Args:
            editions: The editions to offer, oldest first.
            parent: Optional parent widget.
            title: The window title (the *Update Tax Configuration from Repo…* flow
                reuses this dialog with its own title/intro).
            intro: The explanatory paragraph above the picker; a CSV-download
                default is used when omitted.
            accept_text: The label on the accept button.
        """
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)

        if not editions:
            raise ValueError("EditionDownloadDialog needs at least one edition to offer")
        self._editions = tuple(editions)

        self.edition_combo = QComboBox()
        for offer in self._editions:
            self.edition_combo.addItem(f"{offer.label} — {offer.description}", userData=offer.label)
        self.edition_combo.setCurrentIndex(len(self._editions) - 1)
        self.edition_combo.setToolTip(help_text.EDITION["edition"])
        self.edition_combo.currentIndexChanged.connect(self._update_effective_start)

        self.effective_start_value = QLabel()

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                intro
                or (
                    "Choose the CRA rate-data edition to download. The data is fetched\n"
                    "from canada.ca and stored under %APPDATA%\\Payette\\cra_data."
                )
            )
        )

        form = QFormLayout()
        form.addRow("Edition:", self.edition_combo)
        form.addRow("Effective start:", self.effective_start_value)
        layout.addLayout(form)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        # Name the accept button to make the action explicit.
        ok_button = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setText(accept_text)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        self._update_effective_start()

    def _update_effective_start(self) -> None:
        """Refresh the read-only effective-start label for the selected edition."""
        offer = self._editions[self.edition_combo.currentIndex()]
        self.effective_start_value.setText(offer.effective_start.isoformat())

    def selected_label(self) -> str:
        """Return the chosen edition's label (e.g. ``"2026-01"``)."""
        label = self.edition_combo.currentData()
        assert isinstance(label, str)  # every item is added with a str label above
        return label

    def selected_effective_start(self) -> date:
        """Return the chosen edition's fixed effective-start date."""
        return self._editions[self.edition_combo.currentIndex()].effective_start
