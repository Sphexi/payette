# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Pay Runs panel — read-only recent runs at a glance.

A glance at payroll activity: counts of draft / finalized / imported runs over a
table of the most recent runs (pay date, frequency, type, status, net total). Net
totals are summed in `Decimal` from the stored pay lines — nothing is recomputed
through the engine. The table is capped to the most recent runs so the
panel stays snappy; the cap is disclosed in the summary when it bites.
"""

from __future__ import annotations

from decimal import Decimal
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

from payette.formatting import money, pay_frequency_label
from payette.services import list_runs
from payette.services.payruns import get_lines, totals_from_lines
from payette.ui.panels.base import WorkspacePanel
from payette.ui.panels.tile import EMPHASIS_ACCENT, EMPHASIS_MUTED, EMPHASIS_NORMAL, StatTile
from payette.ui.table_utils import configure_table, fit_table_columns

_HEADERS: tuple[str, ...] = ("Pay date", "Frequency", "Type", "Status", "Net total")

# Most recent runs shown in the table. A single-employer desktop tool has modest
# run volumes; this bound keeps the per-run net summation trivially fast and is
# disclosed in the summary tile when more runs exist than are shown.
_MAX_ROWS = 100


class PayRunsPanel(WorkspacePanel):
    """Read-only list of recent pay runs with a status summary."""

    PANEL_ID = "payruns"
    PANEL_TITLE = "Pay Runs"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the summary tiles and runs table, then load the data."""
        super().__init__(parent, db_path=db_path)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(12)

        self._total = StatTile("Pay runs")
        self._draft = StatTile("Draft")
        self._finalized = StatTile("Finalized")
        self._imported = StatTile("Imported")
        self._tiles = (self._total, self._draft, self._finalized, self._imported)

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
        """Reload the run counts and the most-recent-runs table."""
        runs = list_runs(db_path=self._db_path)
        draft = sum(1 for r in runs if r.status == "draft")
        finalized = sum(1 for r in runs if r.status == "finalized")
        imported = sum(1 for r in runs if r.origin == "imported")

        shown = len(runs) if len(runs) <= _MAX_ROWS else _MAX_ROWS
        total_sub = "" if len(runs) <= _MAX_ROWS else f"showing {shown} most recent"
        self._total.set_value(
            str(len(runs)),
            sub=total_sub,
            emphasis=EMPHASIS_ACCENT if runs else EMPHASIS_MUTED,
        )
        self._draft.set_value(str(draft), emphasis=EMPHASIS_NORMAL if draft else EMPHASIS_MUTED)
        self._finalized.set_value(str(finalized), emphasis=EMPHASIS_NORMAL)
        self._imported.set_value(
            str(imported), emphasis=EMPHASIS_NORMAL if imported else EMPHASIS_MUTED
        )
        for tile in self._tiles:
            tile.apply_theme()

        self._model.removeRows(0, self._model.rowCount())
        for run in runs[:_MAX_ROWS]:
            net = self._run_net(run.id)
            cells = (
                run.pay_date.isoformat(),
                pay_frequency_label(run.pay_period),
                run.origin.capitalize(),
                run.status.capitalize(),
                money(net),
            )
            row = [QStandardItem(text) for text in cells]
            row[-1].setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            for item in row:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._model.appendRow(row)
        fit_table_columns(self.table)

    def _run_net(self, run_id: int | None) -> Decimal:
        """Sum a run's net pay from its stored lines (Decimal; no recompute)."""
        if run_id is None:
            return Decimal("0.00")
        return totals_from_lines(get_lines(run_id, db_path=self._db_path)).net
