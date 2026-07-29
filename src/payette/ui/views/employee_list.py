# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The employee list view.

A modal dialog presenting all employees in a :class:`~PySide6.QtWidgets.QTableView`
with *Add* and *Edit* actions that open the
:class:`~payette.ui.dialogs.employee_dialog.EmployeeDialog`. The table shows only
non-sensitive columns (number, name, province, pay period, status) — SIN, date of
birth, and banking are never displayed in the list; they are
visible only inside the edit form when an operator opens a specific record.

The view is read-through: it (re)loads from
:func:`payette.services.list_employees` after any add/edit so it always reflects
the database.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.employee import Employee
from payette.services import get_employee, list_employees
from payette.ui.dialogs.employee_dialog import EmployeeDialog
from payette.ui.table_utils import configure_table, fit_table_columns

_logger = get_logger("payette.ui.employee_list")

# Column headers for the list. Deliberately excludes all sensitive PII.
_HEADERS: tuple[str, ...] = ("Employee #", "Name", "Province", "Pay period", "Status")

# The Qt.ItemDataRole under which each row stores its employee id (on column 0).
_ID_ROLE = int(Qt.ItemDataRole.UserRole)


class EmployeeListDialog(QDialog):
    """Modal dialog listing employees with add/edit actions."""

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Build the table, wire the buttons, and load the current employees.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the service calls. Defaults to
                the configured database.
        """
        super().__init__(parent)
        self._db_path = db_path
        self.setWindowTitle("Employees")
        self.setModal(True)
        self.resize(640, 400)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        # Resizable columns filling the list width (all tables in the app resize).
        configure_table(self.table, fill=True)
        self.table.doubleClicked.connect(lambda _index: self._on_edit())

        self.add_button = QPushButton("Add…")
        self.edit_button = QPushButton("Edit…")
        self.close_button = QPushButton("Close")
        self.add_button.clicked.connect(self._on_add)
        self.edit_button.clicked.connect(self._on_edit)
        self.close_button.clicked.connect(self.accept)

        buttons = QHBoxLayout()
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.edit_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addLayout(buttons)

        self.refresh()

    def refresh(self) -> None:
        """Reload the employee rows from the database into the table model."""
        self._model.removeRows(0, self._model.rowCount())
        for employee in list_employees(db_path=self._db_path):
            self._append_row(employee)
        fit_table_columns(self.table)

    def _append_row(self, employee: Employee) -> None:
        """Append one employee as a non-editable, id-tagged table row."""
        number_item = QStandardItem(employee.employee_number)
        number_item.setData(employee.id, _ID_ROLE)
        row = [
            number_item,
            QStandardItem(employee.full_name),
            QStandardItem(employee.province_of_employment),
            QStandardItem(str(employee.pay_period)),
            QStandardItem(employee.status),
        ]
        self._model.appendRow(row)

    def _selected_employee_id(self) -> int | None:
        """Return the id of the selected row's employee, or ``None`` if no row."""
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            return None
        item = self._model.item(indexes[0].row(), 0)
        value = item.data(_ID_ROLE)
        return int(value) if value is not None else None

    def _on_add(self) -> None:
        """Open the add-employee dialog and refresh on success."""
        dialog = EmployeeDialog(self, employee=None, db_path=self._db_path)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh()

    def _on_edit(self) -> None:
        """Open the edit dialog for the selected employee and refresh on success."""
        employee_id = self._selected_employee_id()
        if employee_id is None:
            QMessageBox.information(self, "Edit employee", "Select an employee to edit.")
            return

        employee = get_employee(employee_id, db_path=self._db_path)
        if employee is None:  # pragma: no cover - row exists but was just deleted
            QMessageBox.warning(self, "Edit employee", "That employee no longer exists.")
            self.refresh()
            return

        dialog = EmployeeDialog(self, employee=employee, db_path=self._db_path)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh()
