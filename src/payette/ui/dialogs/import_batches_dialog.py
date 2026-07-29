# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Import-batch manager: list, complete, and reverse batches.

A modeless workspace panel listing every
:class:`~payette.models.imports.ImportBatch` with its source, tax year, row count,
and status, and offering the two batch-level operations it requires:

* **Complete…** — open the draft-completion editor for a draft batch (the
  QuickBooks split flow).
* **Reverse** — delete a batch and all the imported runs/lines it produced
  ("reversible by batch"), after confirmation.

The dialog is thin: it renders :func:`payette.services.imports.list_import_batches`
and delegates operations to the import service.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.services import (
    ImportServiceError,
    batch_status,
    list_import_batches,
    reverse_batch,
)
from payette.ui.dialogs.complete_import_dialog import CompleteImportDialog
from payette.ui.event_bus import get_event_bus
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns

_logger = get_logger("payette.ui.import_batches_dialog")

_COL_ID = 0
_COL_SOURCE = 1
_COL_YEAR = 2
_COL_ROWS = 3
_COL_STATUS = 4
_COL_IMPORTED = 5
_COL_NOTES = 6

_HEADERS: tuple[str, ...] = (
    "Batch",
    "Source",
    "Tax year",
    "Rows",
    "Status",
    "Imported at",
    "Notes",
)

_ID_ROLE = int(Qt.ItemDataRole.UserRole)


class ImportBatchesDialog(WorkspacePanel):
    """Modeless workspace panel to list, complete, and reverse import batches."""

    PANEL_ID = "import_batches"
    PANEL_TITLE = "Import Batches"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Build the batch table and its action buttons.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target. Defaults to the configured database.
        """
        super().__init__(parent, db_path=db_path)
        self.resize(820, 420)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        # Resizable columns filling the width (all tables resize).
        configure_table(self.table, fill=True)

        self.complete_button = QPushButton("Complete…")
        self.reverse_button = QPushButton("Reverse")
        self.complete_button.clicked.connect(self._on_complete)
        self.reverse_button.clicked.connect(self._on_reverse)

        buttons = QHBoxLayout()
        buttons.addWidget(self.complete_button)
        buttons.addWidget(self.reverse_button)
        buttons.addStretch(1)

        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addLayout(buttons)

        self._reload()

    def refresh(self) -> None:
        """Reload the batch list (the panel's read-only refresh)."""
        self._reload()

    def _reload(self) -> None:
        """Refresh the batch list from the database."""
        self._model.removeRows(0, self._model.rowCount())
        for batch in list_import_batches(db_path=self._db_path):
            status = batch_status(batch.id, db_path=self._db_path) if batch.id is not None else "?"
            id_item = _readonly(str(batch.id))
            id_item.setData(batch.id, _ID_ROLE)
            self._model.appendRow(
                [
                    id_item,
                    _readonly(batch.source),
                    _readonly(str(batch.tax_year)),
                    _readonly(str(batch.row_count)),
                    _readonly(status),
                    _readonly(batch.imported_at.isoformat(sep=" ", timespec="minutes")),
                    _readonly(batch.notes or ""),
                ]
            )
        fit_table_columns(self.table)

    def _selected_batch_id(self) -> int | None:
        """Return the selected batch id, or ``None`` when no row is selected."""
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self._model.item(rows[0].row(), _COL_ID)
        value = item.data(_ID_ROLE)
        return int(value) if value is not None else None

    def _on_complete(self) -> None:
        """Open the completion editor for the selected batch."""
        batch_id = self._selected_batch_id()
        if batch_id is None:
            QMessageBox.information(self, "Import batches", "Select a batch first.")
            return
        CompleteImportDialog(batch_id, self, db_path=self._db_path).exec()
        self._reload()
        # Completing a batch materializes imported runs/lines — refresh other
        # open panels (pay runs, dashboard, reports) live.
        get_event_bus().import_finalized.emit()

    def _on_reverse(self) -> None:
        """Reverse (delete) the selected batch after confirmation."""
        batch_id = self._selected_batch_id()
        if batch_id is None:
            QMessageBox.information(self, "Import batches", "Select a batch first.")
            return
        answer = QMessageBox.question(
            self,
            "Reverse import batch",
            f"Reverse batch #{batch_id}? This deletes all imported runs and lines "
            "it created. This cannot be undone.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            reverse_batch(batch_id, db_path=self._db_path)
        except ImportServiceError as exc:
            QMessageBox.warning(self, "Reverse import batch", str(exc))
            return
        _logger.info("import_batch_reversed_via_ui", batch_id=batch_id)
        self._reload()
        # Reversing deletes the imported runs/lines — refresh other panels.
        get_event_bus().import_finalized.emit()


def _readonly(text: str) -> QStandardItem:
    """Return a non-editable table item."""
    item = QStandardItem(text)
    item.setEditable(False)
    return item
