# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Completion editor for a draft import batch.

The follow-through for a QuickBooks import: the Journal export carries only a
single lumped withholding (parked in ``federal_tax``), so its batch lands as a
**draft**. This editor lists the batch's lines with the fixed ``gross``/``net``
read-only and the withholding fields editable, so the operator re-splits the lump
into CPP / CPP2 / EI / provincial tax while a live **Balance** column confirms
each line still reconciles (``gross + bonus - Σ deductions == net``).

*Save* rewrites the draft batch in place
(:func:`payette.services.imports.replace_draft_batch_lines`, preserving each run's
pay period); *Finalize* saves and then locks the batch
(:func:`payette.services.imports.finalize_batch`) so it feeds YTD/T4. A line whose
split does not reconcile blocks the save with its row identified.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.imports import ImportedLineInput
from payette.models.validators import parse_money
from payette.services import (
    BatchLine,
    ImportServiceError,
    finalize_batch,
    get_batch_lines,
    list_employees,
    replace_draft_batch_lines,
)
from payette.ui.table_utils import configure_table, fit_table_columns

_logger = get_logger("payette.ui.complete_import_dialog")

_COL_DATE = 0
_COL_EMPLOYEE = 1
_COL_GROSS = 2
_COL_BONUS = 3
_COL_FED = 4
_COL_PROV = 5
_COL_CPP = 6
_COL_CPP2 = 7
_COL_EI = 8
_COL_RPP = 9
_COL_UNION = 10
_COL_OTHER = 11
_COL_NET = 12
_COL_BALANCE = 13

_HEADERS: tuple[str, ...] = (
    "Pay date",
    "Employee",
    "Gross",
    "Bonus",
    "Federal tax",
    "Provincial tax",
    "CPP",
    "CPP2",
    "EI",
    "RPP",
    "Union dues",
    "Other",
    "Net",
    "Balance",
)

# Editable withholding columns, and the ImportedLineInput field each feeds.
_INPUT_COLUMNS: dict[int, str] = {
    _COL_FED: "federal_tax",
    _COL_PROV: "provincial_tax",
    _COL_CPP: "cpp",
    _COL_CPP2: "cpp2",
    _COL_EI: "ei",
    _COL_RPP: "rpp",
    _COL_UNION: "union_dues",
    _COL_OTHER: "other_deductions",
}


class CompleteImportDialog(QDialog):
    """Modal editor to split a draft import batch's withholding and finalize."""

    def __init__(
        self,
        batch_id: int,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Load ``batch_id``'s draft lines into an editable table.

        Args:
            batch_id: The draft import batch to complete.
            parent: Optional parent widget.
            db_path: Optional database target. Defaults to the configured database.
        """
        super().__init__(parent)
        self._batch_id = batch_id
        self._db_path = db_path
        self._rows: list[BatchLine] = []

        self.setWindowTitle(f"Complete Import Batch #{batch_id}")
        self.setModal(True)
        self.resize(1040, 480)

        self.info_label = QLabel(
            "Split the lumped withholding (initially all in Federal tax) into the "
            "correct fields. Each line's Balance must read OK before saving."
        )
        self.info_label.setWordWrap(True)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        self._model.itemChanged.connect(self._on_item_changed)

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.table.verticalHeader().setVisible(False)
        # Resizable, content-sized columns (all tables resize).
        configure_table(self.table)

        self.save_button = QPushButton("Save draft")
        self.finalize_button = QPushButton("Save && Finalize")
        self.close_button = QPushButton("Close")
        self.save_button.clicked.connect(self._on_save)
        self.finalize_button.clicked.connect(self._on_finalize)
        self.close_button.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(self.save_button)
        buttons.addWidget(self.finalize_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self.info_label)
        layout.addWidget(self.table)
        layout.addLayout(buttons)

        self._load()

    def _load(self) -> None:
        """Populate the table from the batch's stored draft lines."""
        names = {e.id: e.full_name for e in list_employees(db_path=self._db_path)}
        self._rows = get_batch_lines(self._batch_id, db_path=self._db_path)
        self._model.blockSignals(True)
        try:
            self._model.removeRows(0, self._model.rowCount())
            for batch_line in self._rows:
                self._append_row(batch_line, names.get(batch_line.line.employee_id, "?"))
        finally:
            self._model.blockSignals(False)
        for row in range(len(self._rows)):
            self._recompute_balance(row)
        fit_table_columns(self.table)

    def _append_row(self, batch_line: BatchLine, employee_name: str) -> None:
        """Append one draft line: identity/gross/net read-only, withholding editable."""
        line = batch_line.line
        cells: list[QStandardItem] = [
            _readonly(batch_line.pay_date.isoformat()),
            _readonly(employee_name),
            _readonly(f"{line.gross:.2f}"),
            _readonly(f"{line.bonus:.2f}"),
            _editable(f"{line.federal_tax:.2f}"),
            _editable(f"{line.provincial_tax:.2f}"),
            _editable(f"{line.cpp:.2f}"),
            _editable(f"{line.cpp2:.2f}"),
            _editable(f"{line.ei:.2f}"),
            _editable(f"{line.rpp:.2f}"),
            _editable(f"{line.union_dues:.2f}"),
            _editable(f"{line.other_deductions:.2f}"),
            _readonly(f"{line.net:.2f}"),
            _readonly(""),
        ]
        self._model.appendRow(cells)

    def _on_item_changed(self, item: QStandardItem) -> None:
        """Recompute a row's Balance when a withholding cell changes."""
        if item.column() in _INPUT_COLUMNS:
            self._recompute_balance(item.row())

    def _recompute_balance(self, row: int) -> None:
        """Set the Balance cell: ``OK`` when the line reconciles, else the difference."""
        batch_line = self._rows[row]
        try:
            deductions = sum(
                (self._cell_amount(row, column) for column in _INPUT_COLUMNS),
                Decimal("0"),
            )
        except ValueError:
            self._set_balance(row, "?")
            return
        line = batch_line.line
        difference = (line.gross + line.bonus - deductions) - line.net
        self._set_balance(row, "OK" if difference == 0 else f"{difference:+.2f}")

    def _set_balance(self, row: int, text: str) -> None:
        """Write the Balance cell without re-triggering ``itemChanged``."""
        self._model.blockSignals(True)
        try:
            self._model.item(row, _COL_BALANCE).setText(text)
        finally:
            self._model.blockSignals(False)

    def _cell_amount(self, row: int, column: int) -> Decimal:
        """Return a money cell as a ``Decimal`` (blank -> zero)."""
        text = self._model.item(row, column).text().strip()
        return parse_money(text) if text else Decimal("0")

    def _collect_lines(self) -> list[ImportedLineInput] | None:
        """Build reconciled lines, or ``None`` after reporting the first bad row."""
        lines: list[ImportedLineInput] = []
        for row, batch_line in enumerate(self._rows):
            line = batch_line.line
            try:
                values = {
                    field: str(self._cell_amount(row, column))
                    for column, field in _INPUT_COLUMNS.items()
                }
            except ValueError as exc:
                self._report_row(row, f"invalid amount: {exc}")
                return None
            try:
                lines.append(
                    ImportedLineInput.model_validate(
                        {
                            "employee_id": line.employee_id,
                            "pay_date": batch_line.pay_date,
                            "period_start": batch_line.period_start,
                            "period_end": batch_line.period_end,
                            "pay_period": batch_line.pay_period,
                            "gross": str(line.gross),
                            "bonus": str(line.bonus),
                            "net": str(line.net),
                            **values,
                        }
                    )
                )
            except ValidationError:
                self._report_row(row, "the split does not reconcile to net (Balance must be OK)")
                return None
        return lines

    def _report_row(self, row: int, reason: str) -> None:
        """Warn about the first line that could not be saved."""
        batch_line = self._rows[row]
        QMessageBox.warning(
            self,
            "Complete import",
            f"Line for {batch_line.pay_date.isoformat()} could not be saved: {reason}.",
        )

    def _save(self) -> bool:
        """Persist the current split as a draft. Returns whether it saved."""
        lines = self._collect_lines()
        if lines is None:
            return False
        try:
            replace_draft_batch_lines(self._batch_id, lines, db_path=self._db_path)
        except ImportServiceError as exc:
            QMessageBox.warning(self, "Complete import", str(exc))
            return False
        _logger.info("import_batch_split_saved", batch_id=self._batch_id, row_count=len(lines))
        return True

    def _on_save(self) -> None:
        """Save the current split (draft) and confirm."""
        if self._save():
            QMessageBox.information(self, "Complete import", "Draft saved.")

    def _on_finalize(self) -> None:
        """Save the split, then finalize the batch so it feeds YTD/T4."""
        if not self._save():
            return
        try:
            finalize_batch(self._batch_id, db_path=self._db_path)
        except ImportServiceError as exc:
            QMessageBox.warning(self, "Complete import", str(exc))
            return
        _logger.info("import_batch_finalized_via_ui", batch_id=self._batch_id)
        QMessageBox.information(
            self, "Complete import", "Batch finalized. It now feeds YTD and T4."
        )
        self.accept()


def _readonly(text: str) -> QStandardItem:
    """Return a non-editable table item."""
    item = QStandardItem(text)
    item.setEditable(False)
    return item


def _editable(text: str) -> QStandardItem:
    """Return an editable table item."""
    return QStandardItem(text)
