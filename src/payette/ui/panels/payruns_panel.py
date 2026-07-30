# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Pay Runs panel — recent runs at a glance, with draft lifecycle actions.

A glance at payroll activity: counts of draft / finalized / imported runs over a
table of the most recent runs (pay date, frequency, type, status, net total). Net
totals are summed in `Decimal` from the stored pay lines — nothing is recomputed
through the engine. The table is capped to the most recent runs so the
panel stays snappy; the cap is disclosed in the summary when it bites.

The panel's *rendering* is read-only, but a right-click (or double-click) on a
native run row offers the run's lifecycle actions, which go through the ordinary
service + dialog paths and announce their result on the
:mod:`~payette.ui.event_bus` so every open panel refreshes:

* a **draft** row → Edit / finalize (reopens the pay-run dialog on the draft) or
  Delete;
* a **finalized** row → Reopen (unlock to a draft), guarded by
  :func:`~payette.services.check_reopen_finalized` so a run that later work
  depends on cannot be silently desynced.

Imported entries are managed from Imports and carry no actions here.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QModelIndex, QPoint, Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QMenu,
    QMessageBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.formatting import money, pay_frequency_label
from payette.models.payrun import PayRun
from payette.services import (
    PayRunServiceError,
    check_reopen_finalized,
    delete_run,
    list_runs,
    reopen_finalized_run,
)
from payette.services.payruns import get_lines, totals_from_lines
from payette.ui.event_bus import get_event_bus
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
        # Right-click / double-click drive the per-run lifecycle actions.
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_context_menu)
        self.table.doubleClicked.connect(self._on_double_click)
        root.addWidget(self.table)

        # Runs aligned to the table rows (same order, capped at _MAX_ROWS), so a
        # clicked row maps back to its PayRun for the lifecycle actions.
        self._runs: list[PayRun] = []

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
        self._runs = list(runs[:_MAX_ROWS])
        for run in self._runs:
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

    # ── Row → run mapping and lifecycle actions ─────────────────────────────── #

    def _run_at(self, row: int) -> PayRun | None:
        """Return the :class:`PayRun` shown on ``row``, or ``None`` if out of range."""
        if 0 <= row < len(self._runs):
            return self._runs[row]
        return None

    def _on_context_menu(self, pos: QPoint) -> None:
        """Show the lifecycle menu for the native run under the cursor, if any."""
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        run = self._run_at(index.row())
        if run is None or run.id is None or run.origin != "native":
            return

        menu = QMenu(self)
        if run.status == "draft":
            edit_action = menu.addAction("&Edit / finalize draft…")
            delete_action = menu.addAction("&Delete draft…")
        elif run.status == "finalized":
            edit_action = None
            delete_action = None
            reopen_action = menu.addAction("&Reopen (unlock to draft)…")
        else:  # pragma: no cover - only draft/finalized statuses exist
            return

        chosen = menu.exec(self.table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if run.status == "draft":
            if chosen is edit_action:
                self._edit_run(run)
            elif chosen is delete_action:
                self._delete_run(run)
        elif chosen is reopen_action:
            self._reopen_run(run)

    def _on_double_click(self, index: QModelIndex) -> None:
        """Double-click a native draft row to reopen it for edit / finalize."""
        if not index.isValid():
            return
        run = self._run_at(index.row())
        if run is None or run.id is None or run.origin != "native" or run.status != "draft":
            return
        self._edit_run(run)

    def _edit_run(self, run: PayRun) -> None:
        """Reopen the pay-run dialog on a draft run to edit, recompute, or finalize."""
        # Imported lazily to avoid any import cycle at panel-registry load time.
        from payette.ui.dialogs import PayRunDialog

        assert run.id is not None  # callers only pass persisted runs
        dialog = PayRunDialog(self.window(), db_path=self._db_path, pay_run_id=run.id)
        dialog.exec()
        self.refresh()
        get_event_bus().pay_run_finalized.emit()

    def _delete_run(self, run: PayRun) -> None:
        """Confirm and delete a draft run (removing its lines), then refresh."""
        confirm = QMessageBox.question(
            self,
            "Delete draft pay run",
            f"Delete the draft pay run for {run.pay_date.isoformat()}?\n\n"
            "This removes the computed draft and all its lines. It cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        assert run.id is not None  # callers only pass persisted runs
        try:
            delete_run(run.id, db_path=self._db_path)
        except PayRunServiceError as exc:
            QMessageBox.warning(self, "Delete draft pay run", str(exc))
            return
        self.refresh()
        get_event_bus().pay_run_finalized.emit()

    def _reopen_run(self, run: PayRun) -> None:
        """Unlock a finalized run back to a draft (guarded), then reopen it for edit.

        Runs the :func:`~payette.services.check_reopen_finalized` pre-check: hard
        blocks refuse with reasons; soft warnings ask for confirmation. On success
        the run is unlocked and immediately reopened in the pay-run dialog.
        """
        assert run.id is not None  # callers only pass persisted runs
        check = check_reopen_finalized(run.id, db_path=self._db_path)
        if check.blocked:
            QMessageBox.warning(
                self,
                "Reopen pay run",
                "This finalized pay run cannot be reopened:\n\n"
                + "\n\n".join(f"• {reason}" for reason in check.blocked),
            )
            return
        prompt = (
            f"Unlock the finalized pay run for {run.pay_date.isoformat()} back to a "
            "draft so it can be edited, recomputed, or deleted?"
        )
        if check.warnings:
            prompt += "\n\n" + "\n\n".join(f"⚠ {warning}" for warning in check.warnings)
        confirm = QMessageBox.question(
            self,
            "Reopen pay run",
            prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        try:
            reopen_finalized_run(run.id, db_path=self._db_path)
        except PayRunServiceError as exc:
            QMessageBox.warning(self, "Reopen pay run", str(exc))
            return
        self.refresh()
        get_event_bus().pay_run_finalized.emit()
        self._edit_run(run)
