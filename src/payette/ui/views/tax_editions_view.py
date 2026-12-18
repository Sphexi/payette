# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Tax Editions panel: installed editions by tax year and any coverage gap."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QLabel,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.services import get_tax_edition_overview
from payette.ui import help_text
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns

_HEADERS: tuple[str, ...] = ("Tax year", "Edition", "Effective", "Status")


class TaxEditionsView(WorkspacePanel):
    """Modeless panel listing installed tax editions grouped by tax year."""

    PANEL_ID = "tax_editions"
    PANEL_TITLE = "Tax Editions"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
        today: date | None = None,
    ) -> None:
        """Build the table and gap summary, then load the installed editions."""
        super().__init__(parent, db_path=db_path)
        self._today = today
        self.resize(720, 360)

        self.gap_label = QLabel()
        self.gap_label.setWordWrap(True)
        self.gap_label.setToolTip(help_text.TAX_EDITIONS["gap"])

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        configure_table(self.table, fill=True)
        self.table.setToolTip(help_text.TAX_EDITIONS["table"])

        layout = QVBoxLayout(self)
        layout.addWidget(self.gap_label)
        layout.addWidget(self.table, 1)

        self.refresh()

    def refresh(self) -> None:
        """Reload the installed editions and recompute the coverage gap."""
        overview = get_tax_edition_overview(self._today or date.today(), db_path=self._db_path)
        self._model.removeRows(0, self._model.rowCount())
        gaps: list[str] = []
        for group in overview.groups:
            if group.gap_message is not None:
                gaps.append(group.gap_message)
                self._append_row(str(group.tax_year), "—", "—", "Not installed")
            for row in group.editions:
                self._append_row(
                    str(group.tax_year), row.label, row.effective_start.isoformat(), row.status
                )
        self.gap_label.setText("\n".join(gaps))
        self.gap_label.setVisible(bool(gaps))
        fit_table_columns(self.table)

    def _append_row(self, *cells: str) -> None:
        """Append one non-editable row."""
        items = [QStandardItem(text) for text in cells]
        for item in items:
            item.setEditable(False)
        self._model.appendRow(items)
