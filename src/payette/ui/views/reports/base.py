# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Base class shared by every report panel.

Each report is a small :class:`ReportDialog` subclass that supplies its own filter
controls (a year spinbox, a run selector, checkboxes, …) and a
:meth:`ReportDialog.build_table` hook returning an assembled
:class:`~payette.output.reports.ReportTable`. This base owns everything common:
the configured :class:`~PySide6.QtWidgets.QTableView`, the refresh cycle, the
uniform **Export…** picker, and the worker-thread plumbing (copied from the
year-end view) that runs file generation off the GUI thread and offers to open
the result.

These are modeless :class:`~payette.ui.panels.base.WorkspacePanel`\\s so several
reports can be open and compared side by side in the MDI workspace; the base is
a panel and each subclass declares a stable
:attr:`~payette.ui.panels.base.WorkspacePanel.PANEL_ID`.

Subclass contract:

* Set :attr:`PANEL_ID` and :attr:`PANEL_TITLE` (the latter matching the ``title``
  passed to ``super().__init__``).
* Implement :meth:`build_filters` to add filter widgets to ``self.filter_bar``
  and connect their ``changed`` signals to :meth:`refresh`.
* Implement :meth:`build_table` to read the current filter state and return a
  :class:`ReportTable`, or ``None`` when a required selection is missing.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtCore import QThreadPool, QUrl
from PySide6.QtGui import QDesktopServices, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.output.reports import ReportTable, write_report
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns
from payette.ui.views.reports.report_table_widget import (
    choose_export_target,
    populate_report_model,
)
from payette.ui.workers import Worker, cancel_workers

_logger = get_logger("payette.ui.views.reports")

# Year-spinbox bounds shared by the reports that filter by tax year.
_YEAR_MIN = 2015
_YEAR_MAX = 2035


class ReportDialog(WorkspacePanel):
    """Modeless base panel: filter bar, report table, and uniform export."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        title: str,
        db_path: Path | str | None = None,
    ) -> None:
        """Assemble the filter bar, table view, and export action.

        Args:
            parent: Optional parent widget.
            title: The panel window title (also used for message-box captions).
            db_path: Optional database target for the service calls. Defaults to
                the configured (open-vault) database.
        """
        super().__init__(parent, db_path=db_path)
        self._table: ReportTable | None = None
        self._active_workers: list[Worker] = []
        # Guards :meth:`refresh` while the filter widgets are still being built:
        # populating a combo fires ``currentIndexChanged`` before its sibling
        # widgets (and the model) exist, so refresh must no-op until fully built.
        self._ready = False
        self.setWindowTitle(title)
        self.resize(940, 520)

        self._model = QStandardItemModel(self)

        self.filter_bar = QHBoxLayout()
        self.build_filters()
        self.filter_bar.addStretch(1)

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        # Operator-resizable columns, sized to content + padding after each refresh
        # so a money column isn't locked exactly to the width of "0.00".
        configure_table(self.table)

        self._subtitle_label = QLabel("")
        self._subtitle_label.setWordWrap(True)

        self.export_button = QPushButton("Export…")
        self.export_button.clicked.connect(self._on_export)
        actions = QHBoxLayout()
        actions.addWidget(self._subtitle_label, 1)
        actions.addWidget(self.export_button)

        layout = QVBoxLayout(self)
        layout.addLayout(self.filter_bar)
        layout.addWidget(self.table)
        layout.addLayout(actions)

        self._ready = True
        self.refresh()

    def teardown(self) -> None:
        """Cancel and detach in-flight export workers before close."""
        cancel_workers(self._active_workers)
        self._active_workers.clear()

    # ── Subclass hooks ────────────────────────────────────────────────────────

    def build_filters(self) -> None:
        """Add filter widgets to ``self.filter_bar`` (overridden by subclasses)."""

    def build_table(self) -> ReportTable | None:
        """Assemble the report from the current filter state.

        Returns:
            The assembled :class:`ReportTable`, or ``None`` when a required
            selection (e.g. a pay run) is not yet chosen.
        """
        raise NotImplementedError

    # ── Shared filter-widget factories ────────────────────────────────────────

    def _add_year_spin(self, label: str = "Tax year:") -> QSpinBox:
        """Add a tax-year spinbox (defaulting to the current year) to the bar."""
        spin = QSpinBox()
        spin.setRange(_YEAR_MIN, _YEAR_MAX)
        spin.setValue(min(max(date.today().year, _YEAR_MIN), _YEAR_MAX))
        spin.valueChanged.connect(lambda _value: self.refresh())
        self.filter_bar.addWidget(QLabel(label))
        self.filter_bar.addWidget(spin)
        self.filter_bar.addSpacing(12)
        return spin

    def _add_combo(self, label: str) -> QComboBox:
        """Add a labelled combo box (populated by the caller) to the bar."""
        combo = QComboBox()
        combo.currentIndexChanged.connect(lambda _index: self.refresh())
        self.filter_bar.addWidget(QLabel(label))
        self.filter_bar.addWidget(combo)
        self.filter_bar.addSpacing(12)
        return combo

    def _add_checkbox(self, label: str, *, checked: bool) -> QCheckBox:
        """Add a check box (wired to :meth:`refresh`) to the bar."""
        box = QCheckBox(label)
        box.setChecked(checked)
        box.stateChanged.connect(lambda _state: self.refresh())
        self.filter_bar.addWidget(box)
        self.filter_bar.addSpacing(12)
        return box

    # ── Refresh + export ──────────────────────────────────────────────────────

    def refresh(self) -> None:
        """Rebuild the report table and reload it into the view.

        Any error raised while assembling (missing CRA data, an absent run) is
        surfaced as an informational message and leaves the table empty rather
        than crashing the dialog.
        """
        if not self._ready:
            return
        try:
            table = self.build_table()
        except Exception as exc:  # surface any assembly failure, keep the dialog alive
            _logger.warning("report_build_failed", error=str(exc))
            self._table = None
            self._model.clear()
            self._subtitle_label.setText("")
            QMessageBox.information(self, self.windowTitle(), str(exc))
            return
        self._table = table
        if table is None:
            self._model.clear()
            self._subtitle_label.setText("Make a selection to build this report.")
            return
        populate_report_model(self._model, table)
        fit_table_columns(self.table)
        self._subtitle_label.setText(table.subtitle or "")

    def _on_export(self) -> None:
        """Pick a format + path, then write the report on a worker thread."""
        table = self._table
        if table is None:
            QMessageBox.information(self, self.windowTitle(), "There is nothing to export yet.")
            return
        target = choose_export_target(self, table)
        if target is None:
            return
        fmt, path = target
        self._start_export_worker(table, fmt, path)

    # ── Worker plumbing (mirrors the year-end view) ───────────────────────────

    def _start_export_worker(self, table: ReportTable, fmt: str, path: Path) -> None:
        """Run :func:`write_report` off the GUI thread, offering to open on success."""
        self.export_button.setEnabled(False)
        self.statusMessage(f"Exporting {table.title.lower()}…")
        worker = Worker(write_report, table, fmt, path)
        worker.signals.finished.connect(lambda _result, w=worker: self._on_export_finished(w, path))
        worker.signals.error.connect(lambda message, w=worker: self._on_export_error(w, message))
        self._active_workers.append(worker)
        QThreadPool.globalInstance().start(worker)

    def _on_export_finished(self, worker: Worker, path: Path) -> None:
        """Drop the finished worker and offer to open the written file."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self.export_button.setEnabled(True)
        self.statusMessage("Report exported.")
        answer = QMessageBox.question(
            self,
            "Export report",
            f"Report saved to:\n{path}\n\nOpen it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _on_export_error(self, worker: Worker, message: str) -> None:
        """Report a failed export to the operator."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self.export_button.setEnabled(True)
        self.statusMessage("Export failed.")
        QMessageBox.warning(self, "Export report", f"Could not export the report:\n{message}")

    def statusMessage(self, message: str) -> None:  # noqa: N802 - Qt-style helper name
        """Show a transient message on the top-level window's status bar, if any.

        As a modeless panel the immediate parent is the ``QMdiSubWindow``, so this
        resolves the top-level window (the main window) to reach its status bar.
        """
        window = self.window()
        status = getattr(window, "statusBar", None)
        if callable(status):
            status().showMessage(message, 5000)
