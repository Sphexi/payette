# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Employee Roster panel — read-only headcount + roster.

A glance at the workforce: total headcount with an active/terminated split, over a
table of employees. Deliberately **no PII** — it shows only employee
number, name, province of employment, pay frequency, and status. Never SIN, date
of birth, address, or banking details.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.formatting import pay_frequency_label
from payette.services import list_employees
from payette.ui.panels.base import WorkspacePanel
from payette.ui.panels.tile import EMPHASIS_ACCENT, EMPHASIS_MUTED, EMPHASIS_NORMAL, StatTile
from payette.ui.table_utils import configure_table, fit_table_columns

_HEADERS: tuple[str, ...] = ("Employee #", "Name", "Province", "Pay frequency", "Status")


class EmployeeRosterPanel(WorkspacePanel):
    """Read-only employee roster with a headcount summary."""

    PANEL_ID = "roster"
    PANEL_TITLE = "Employee Roster"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the summary tiles and roster table, then load the data."""
        super().__init__(parent, db_path=db_path)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(12)

        self._headcount = StatTile("Employees")
        self._active = StatTile("Active")
        self._terminated = StatTile("Terminated")
        self._tiles = (self._headcount, self._active, self._terminated)

        summary = QHBoxLayout()
        summary.setSpacing(10)
        for tile in self._tiles:
            summary.addWidget(tile)
        root.addLayout(summary)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        # Resizable columns filling the panel width (all tables in the app resize).
        configure_table(self.table, fill=True)
        root.addWidget(self.table)

        self.refresh()

    def refresh(self) -> None:
        """Reload the roster and headcount from the employee service."""
        employees = list_employees(db_path=self._db_path)
        active = sum(1 for e in employees if e.status == "active")
        terminated = len(employees) - active

        self._headcount.set_value(
            str(len(employees)),
            emphasis=EMPHASIS_ACCENT if employees else EMPHASIS_MUTED,
        )
        self._active.set_value(str(active), emphasis=EMPHASIS_NORMAL)
        self._terminated.set_value(
            str(terminated), emphasis=EMPHASIS_MUTED if terminated == 0 else EMPHASIS_NORMAL
        )
        for tile in self._tiles:
            tile.apply_theme()

        self._model.removeRows(0, self._model.rowCount())
        for employee in employees:
            name = f"{employee.first_name} {employee.last_name}".strip()
            cells = (
                employee.employee_number,
                name,
                employee.province_of_employment,
                pay_frequency_label(employee.pay_period),
                employee.status.capitalize(),
            )
            row = [QStandardItem(text) for text in cells]
            for item in row:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._model.appendRow(row)
        fit_table_columns(self.table)
