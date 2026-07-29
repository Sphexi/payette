# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The *Tools → Download CRA Edition…* edition-selection dialog.

Payette calculates deductions from the CRA's T4127 rate data, versioned by
*edition* (e.g. ``2026-01``). The data is Crown copyright, so it is not bundled;
the operator downloads it at runtime. This modal dialog lets the operator pick an
edition to fetch and confirm; the actual download runs off the GUI thread on a
:class:`payette.ui.workers.Worker` dispatched by
:meth:`payette.ui.main_window.MainWindow._start_edition_download`.

Only editions the bundled download manifest can actually serve are offered. The
manifest (:data:`payette.engine.downloader.CRA_CSV_MANIFEST`) targets the January
2026 CSV filenames (``…-01-26e.csv``), so ``2026-01`` is the sole current option;
new editions are added to :data:`AVAILABLE_EDITIONS` alongside their manifest. An
edition's *effective start* is a fixed property of the CRA edition (not an operator
choice), so it is shown read-only and paired with the selected label.
"""

from __future__ import annotations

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

from payette.ui import help_text

# Editions the bundled CRA download manifest can fetch, newest last. Each entry is
# ``(label, effective_start, human description)``. The manifest currently targets
# the January 2026 (122nd) edition only; add future editions here together with the
# manifest that serves them so an operator can never pick an edition whose data the
# app cannot correctly download.
AVAILABLE_EDITIONS: tuple[tuple[str, date, str], ...] = (
    ("2026-01", date(2026, 1, 1), "January 2026 — 122nd edition (effective Jan 1, 2026)"),
)


class EditionDownloadDialog(QDialog):
    """Modal dialog to choose a CRA rate-data edition to download."""

    def __init__(
        self,
        *,
        parent: QWidget | None = None,
        title: str = "Download CRA Edition",
        intro: str | None = None,
        accept_text: str = "Download",
    ) -> None:
        """Build the dialog, populating the edition list from :data:`AVAILABLE_EDITIONS`.

        Args:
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

        self._editions = AVAILABLE_EDITIONS

        self.edition_combo = QComboBox()
        for label, _effective_start, description in self._editions:
            # Store the label as item data; the row index maps back to the tuple.
            self.edition_combo.addItem(description, userData=label)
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
        _label, effective_start, _description = self._editions[self.edition_combo.currentIndex()]
        self.effective_start_value.setText(effective_start.isoformat())

    def selected_label(self) -> str:
        """Return the chosen edition's label (e.g. ``"2026-01"``)."""
        label = self.edition_combo.currentData()
        assert isinstance(label, str)  # every item is added with a str label above
        return label

    def selected_effective_start(self) -> date:
        """Return the chosen edition's fixed effective-start date."""
        return self._editions[self.edition_combo.currentIndex()][1]
