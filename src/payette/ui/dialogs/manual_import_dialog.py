# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Manual imported-entry dialog.

A Qt form to transcribe a historical pay run by hand: the operator picks the pay
date and period, then fills gross / bonus / each deduction for the active
employees, and the **net is computed live** as ``gross + bonus - Σ deductions``.
Saving creates a finalized ``manual`` :class:`~payette.models.imports.ImportBatch`
— imported lines are transcribed, never recomputed, produce no paystub/payment,
and feed YTD/T4 once finalized.

The dialog is thin: it collects inputs, builds
:class:`~payette.models.imports.ImportedLineInput` values, and calls
:func:`payette.services.imports.create_import_batch`. Only rows the operator
actually filled in (a non-zero gross or any deduction) become lines; blank rows
are skipped. Transcription is fast and synchronous — no worker thread here.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QDate, Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDateEdit,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.imports import ImportedLineInput
from payette.models.validators import parse_money
from payette.services import ImportServiceError, create_import_batch, list_employees
from payette.services.imports import manual_net
from payette.ui import help_text
from payette.ui.table_utils import configure_table, fit_table_columns

_logger = get_logger("payette.ui.manual_import_dialog")

# Column layout. Columns 0-1 identify the employee (read-only); 2-13 are the
# editable money inputs; 14 (Net) is computed read-only.
_COL_NUMBER = 0
_COL_NAME = 1
_COL_GROSS = 2
_COL_BONUS = 3
_COL_FED = 4
_COL_PROV = 5
_COL_CPP = 6
_COL_CPP2 = 7
_COL_EI = 8
_COL_RPP = 9
_COL_GROUP_RRSP = 10
_COL_UNION = 11
_COL_CHARITABLE = 12
_COL_OTHER = 13
_COL_NET = 14

_HEADERS: tuple[str, ...] = (
    "Employee #",
    "Name",
    "Gross",
    "Bonus",
    "Federal tax",
    "Provincial tax",
    "CPP",
    "CPP2",
    "EI",
    "RPP",
    "Group RRSP",
    "Union dues",
    "Charitable (46)",
    "Other",
    "Net",
)

# The editable money input columns, and the ImportedLineInput field each feeds.
_INPUT_COLUMNS: dict[int, str] = {
    _COL_GROSS: "gross",
    _COL_BONUS: "bonus",
    _COL_FED: "federal_tax",
    _COL_PROV: "provincial_tax",
    _COL_CPP: "cpp",
    _COL_CPP2: "cpp2",
    _COL_EI: "ei",
    _COL_RPP: "rpp",
    # Group RRSP is a subset of RPP (excluded from T4 box 20), NOT an extra
    # deduction — it feeds the field but is absent from _DEDUCTION_COLUMNS.
    _COL_GROUP_RRSP: "group_rrsp",
    _COL_UNION: "union_dues",
    _COL_CHARITABLE: "charitable_donations",
    _COL_OTHER: "other_deductions",
}

# Deduction columns (everything that reduces net: excludes gross, bonus, and the
# group-RRSP reclassification of RPP).
_DEDUCTION_COLUMNS: tuple[int, ...] = (
    _COL_FED,
    _COL_PROV,
    _COL_CPP,
    _COL_CPP2,
    _COL_EI,
    _COL_RPP,
    _COL_UNION,
    _COL_CHARITABLE,
    _COL_OTHER,
)

_ID_ROLE = int(Qt.ItemDataRole.UserRole)


class ManualImportDialog(QDialog):
    """Modal dialog to transcribe an imported pay run by hand."""

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Build the date/period form and the editable employee-line table.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the service calls. Defaults to
                the configured database.
        """
        super().__init__(parent)
        self._db_path = db_path
        self.setWindowTitle("Manual Imported Entry")
        self.setModal(True)
        self.resize(1000, 480)

        self.pay_date_edit = self._make_date_edit()
        self.pay_date_edit.setToolTip(help_text.MANUAL_IMPORT["pay_date"])
        self.period_start_edit = self._make_date_edit()
        self.period_start_edit.setToolTip(help_text.MANUAL_IMPORT["period_start"])
        self.period_end_edit = self._make_date_edit()
        self.period_end_edit.setToolTip(help_text.MANUAL_IMPORT["period_end"])

        form = QFormLayout()
        form.addRow("Pay date", self.pay_date_edit)
        form.addRow("Period start", self.period_start_edit)
        form.addRow("Period end", self.period_end_edit)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        for _col, _label in enumerate(_HEADERS):
            _item = self._model.horizontalHeaderItem(_col)
            if _item is not None:
                _item.setToolTip(help_text.TABLE_COLUMNS.get(_label, ""))
        self._model.itemChanged.connect(self._on_item_changed)

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.table.verticalHeader().setVisible(False)
        # Resizable, content-sized columns (all tables resize).
        configure_table(self.table)

        self.save_button = QPushButton("Save (imported)")
        self.close_button = QPushButton("Close")
        self.save_button.clicked.connect(self._on_save)
        self.close_button.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(self.save_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.table)
        layout.addLayout(buttons)

        self._load_roster()

    @staticmethod
    def _make_date_edit() -> QDateEdit:
        """Return a calendar-popup date editor defaulting to today."""
        edit = QDateEdit()
        edit.setCalendarPopup(True)
        edit.setDisplayFormat("yyyy-MM-dd")
        edit.setDate(QDate.currentDate())
        return edit

    def _load_roster(self) -> None:
        """Populate one editable row per active employee, all amounts blank."""
        self._model.removeRows(0, self._model.rowCount())
        for employee in list_employees(db_path=self._db_path):
            if employee.status != "active":
                continue
            self._append_employee_row(employee)
        fit_table_columns(self.table)

    def _append_employee_row(self, employee: object) -> None:
        """Append one employee row: identity read-only, amounts editable, net computed."""
        number_item = QStandardItem(getattr(employee, "employee_number", ""))
        number_item.setData(getattr(employee, "id", None), _ID_ROLE)
        number_item.setEditable(False)
        name_item = QStandardItem(getattr(employee, "full_name", ""))
        name_item.setEditable(False)

        row: list[QStandardItem] = [number_item, name_item]
        for column in range(_COL_GROSS, _COL_NET):
            item = QStandardItem("0.00" if column in (_COL_GROSS, *_INPUT_COLUMNS) else "")
            row.append(item)
        net_item = QStandardItem("0.00")
        net_item.setEditable(False)
        row.append(net_item)
        self._model.appendRow(row)

    def _on_item_changed(self, item: QStandardItem) -> None:
        """Recompute the row's Net when an editable money cell changes."""
        if item.column() not in _INPUT_COLUMNS:
            return
        self._recompute_net(item.row())

    def _recompute_net(self, row: int) -> None:
        """Set the Net cell to ``gross + bonus - Σ deductions`` for ``row``.

        Unparseable input shows ``?`` in the Net cell rather than raising; the
        save handler re-validates and reports the offending field.
        """
        try:
            gross = self._cell_amount(row, _COL_GROSS)
            bonus = self._cell_amount(row, _COL_BONUS)
            deductions = sum(
                (self._cell_amount(row, column) for column in _DEDUCTION_COLUMNS),
                Decimal("0"),
            )
        except ValueError:
            self._set_net_text(row, "?")
            return
        self._set_net_text(row, f"{manual_net(gross, bonus, deductions):.2f}")

    def _set_net_text(self, row: int, text: str) -> None:
        """Write the Net cell without re-triggering ``itemChanged``."""
        self._model.blockSignals(True)
        try:
            self._model.item(row, _COL_NET).setText(text)
        finally:
            self._model.blockSignals(False)

    def _cell_amount(self, row: int, column: int) -> Decimal:
        """Return a money cell as a ``Decimal`` (blank -> zero)."""
        text = self._model.item(row, column).text().strip()
        return parse_money(text) if text else Decimal("0")

    def _row_is_blank(self, row: int) -> bool:
        """Return whether every editable money cell in ``row`` is zero/blank."""
        for column in _INPUT_COLUMNS:
            text = self._model.item(row, column).text().strip()
            if text and parse_money(text) != 0:
                return False
        return True

    def _on_save(self) -> None:
        """Build imported lines from the filled rows and create a manual batch."""
        pay_date = self._python_date(self.pay_date_edit)
        period_start = self._python_date(self.period_start_edit)
        period_end = self._python_date(self.period_end_edit)

        lines: list[ImportedLineInput] = []
        try:
            for row in range(self._model.rowCount()):
                if self._row_is_blank(row):
                    continue
                lines.append(self._build_line(row, pay_date, period_start, period_end))
        except ValueError as exc:
            QMessageBox.warning(self, "Manual import", f"Invalid amount: {exc}")
            return

        if not lines:
            QMessageBox.warning(
                self, "Manual import", "Enter at least one employee's amounts to import."
            )
            return

        try:
            batch = create_import_batch(
                source="manual",
                tax_year=pay_date.year,
                lines=lines,
                notes=f"Manual entry for {pay_date.isoformat()}",
                finalize=True,
                db_path=self._db_path,
            )
        except ImportServiceError as exc:
            QMessageBox.warning(self, "Manual import", str(exc))
            return

        _logger.info("manual_import_saved", batch_id=batch.id, row_count=batch.row_count)
        QMessageBox.information(
            self, "Manual import", f"Imported {batch.row_count} line(s) for {pay_date.isoformat()}."
        )
        self.accept()

    def _build_line(
        self, row: int, pay_date: date, period_start: date, period_end: date
    ) -> ImportedLineInput:
        """Build one :class:`ImportedLineInput` from a filled table row."""
        employee_id = self._model.item(row, _COL_NUMBER).data(_ID_ROLE)
        values: dict[str, object] = {
            field: str(self._cell_amount(row, column)) for column, field in _INPUT_COLUMNS.items()
        }
        gross = self._cell_amount(row, _COL_GROSS)
        bonus = self._cell_amount(row, _COL_BONUS)
        deductions = sum(
            (self._cell_amount(row, column) for column in _DEDUCTION_COLUMNS), Decimal("0")
        )
        return ImportedLineInput.model_validate(
            {
                "employee_id": int(employee_id),
                "pay_date": pay_date,
                "period_start": period_start,
                "period_end": period_end,
                "net": str(manual_net(gross, bonus, deductions)),
                **values,
            }
        )

    @staticmethod
    def _python_date(edit: QDateEdit) -> date:
        """Convert a :class:`QDateEdit` value to a :class:`datetime.date`."""
        qdate = edit.date()
        return date(qdate.year(), qdate.month(), qdate.day())
