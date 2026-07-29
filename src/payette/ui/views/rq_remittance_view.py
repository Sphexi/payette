# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Revenu Québec remittance tracker view.

The Quebec parallel to :class:`~payette.ui.views.remittance_view.RemittanceView`.
A modeless workspace panel presenting the employer's Revenu Québec source-deduction +
employer-contribution remittances for a tax year, one row per remittance period,
in a :class:`~PySide6.QtWidgets.QTableView`. Each row shows the period, its RQ due
date, the Québec income tax / QPP / QPP2 / QPIP totals (employee **plus**
employer), the FSS employer contribution, the total owed, and a pending/remitted
status the operator can toggle. Figures are computed over **finalized native QC**
pay lines only — imported entries are excluded by default; an *Include
imported entries* checkbox opts them in, adding their transcribed figures.
The summary is exportable to CSV (a TPZ-1015.R-style recap; the app never submits
or moves money).

The year and frequency selectors drive a read-through recompute
(:func:`payette.services.refresh_rq_remittances`), so the table always reflects
the database. The frequency defaults from the employer's ``rq_remitter_type`` when
it resolves to a supported RQ frequency, else to monthly. When the operator's FSS
rate is unset, a note prompts them to set it (the app never derives the
sliding FSS rate).
"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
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
from payette.services import get_employer, load_app_settings
from payette.services.rq_remittances import (
    ANNUAL,
    MONTHLY,
    QUARTERLY,
    TWICE_MONTHLY,
    WEEKLY,
    RqRemittanceSummary,
    RqRemitterFrequency,
    UnsupportedRqRemitterFrequencyError,
    refresh_rq_remittances,
    resolve_rq_frequency,
    set_rq_remittance_status,
)
from payette.ui import help_text
from payette.ui.event_bus import get_event_bus
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns

_logger = get_logger("payette.ui.rq_remittance_view")

# Column headers. The QPP/QPP2/QPIP columns are employee + employer combined —
# what is actually remitted to Revenu Québec for the period.
_HEADERS: tuple[str, ...] = (
    "Period",
    "Due date",
    "Québec tax",
    "QPP",
    "QPP2",
    "QPIP",
    "FSS",
    "Total owed",
    "Runs",
    "Status",
)

# The full CSV export header — the employee/employer split is broken out here so
# the exported recap reconciles against the RQ TPZ-1015.R components.
_CSV_HEADERS: tuple[str, ...] = (
    "Period",
    "Due date",
    "Québec income tax",
    "QPP (employee)",
    "QPP (employer)",
    "QPP2 (employee)",
    "QPP2 (employer)",
    "QPIP (employee)",
    "QPIP (employer)",
    "FSS (employer)",
    "Total owed",
    "Runs",
    "Lines",
    "Status",
)

# The Qt.ItemDataRole under which each row stores its period label (on column 0).
_LABEL_ROLE = int(Qt.ItemDataRole.UserRole)

# The RQ remitter frequencies offered in the selector, label -> value.
_FREQUENCY_CHOICES: tuple[tuple[str, RqRemitterFrequency], ...] = (
    ("Annual", ANNUAL),
    ("Quarterly", QUARTERLY),
    ("Monthly", MONTHLY),
    ("Twice-monthly", TWICE_MONTHLY),
    ("Weekly", WEEKLY),
)

# The RQ frequency values, used to validate the combo's current data.
_FREQUENCY_VALUES: frozenset[RqRemitterFrequency] = frozenset(
    value for _label, value in _FREQUENCY_CHOICES
)

_FSS_UNSET_NOTE = (
    "FSS is 0 — set your FSS rate in Settings so the health-services-fund contribution is "
    "included. Revenu Québec issues your rate (it slides with total payroll and sector); for "
    "total payroll ≤ $1,000,000 it is 1.65% (services / other) or 1.25% (primary & "
    "manufacturing). "
)

_BASE_NOTE = (
    "Totals cover finalized native Quebec pay runs only; imported entries are excluded "
    "unless 'Include imported entries' is ticked (they then add their transcribed figures; "
    "employer QPP/QPP2 is still matched, but imported lines carry no employer QPIP). "
    "Due dates already roll to the next business day on the Quebec calendar — which includes "
    "Saint-Jean-Baptiste (June 24) and excludes the Civic Holiday — when the statutory date "
    "falls on a weekend or Quebec statutory holiday (TP-1015.G). This is the Revenu Québec "
    "remittance (TPZ-1015.R), separate from the CRA/PD7A remittance."
)


class RqRemittanceView(WorkspacePanel):
    """Modeless workspace panel listing per-period RQ remittances with status tracking."""

    PANEL_ID = "rq_remittances"
    PANEL_TITLE = "Quebec Remittances (Revenu Québec)"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        tax_year: int | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the selectors and table, then load the initial year.

        Args:
            parent: Optional parent widget.
            tax_year: The tax year to show first; defaults to the current year.
            db_path: Optional database target for the service calls. Defaults to
                the configured database.
        """
        super().__init__(parent, db_path=db_path)
        self._summaries: list[RqRemittanceSummary] = []
        self.resize(920, 480)

        self.year_spin = QSpinBox()
        self.year_spin.setRange(2000, 2100)
        self.year_spin.setValue(tax_year if tax_year is not None else date.today().year)
        self.year_spin.setToolTip(help_text.REMITTANCE["year"])
        self.year_spin.valueChanged.connect(lambda _value: self.refresh())

        self.frequency_combo = QComboBox()
        for label, value in _FREQUENCY_CHOICES:
            self.frequency_combo.addItem(label, value)
        self.frequency_combo.setToolTip(help_text.REMITTANCE["frequency"])
        self._select_default_frequency()
        self.frequency_combo.currentIndexChanged.connect(lambda _index: self.refresh())

        # Opt-in: include imported (historical) QC entries. Off by default so the
        # native-only behaviour reasserts each time the view opens.
        self.include_imported_check = QCheckBox("Include imported entries")
        self.include_imported_check.setToolTip(help_text.REMITTANCE["include_imported"])
        self.include_imported_check.toggled.connect(lambda _checked: self.refresh())

        selectors = QHBoxLayout()
        selectors.addWidget(QLabel("Tax year:"))
        selectors.addWidget(self.year_spin)
        selectors.addSpacing(16)
        selectors.addWidget(QLabel("RQ remitter frequency:"))
        selectors.addWidget(self.frequency_combo)
        selectors.addSpacing(16)
        selectors.addWidget(self.include_imported_check)
        selectors.addStretch(1)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        # Resizable columns filling the view width (all tables in the app resize).
        configure_table(self.table, fill=True)

        self.mark_remitted_button = QPushButton("Mark Remitted")
        self.mark_pending_button = QPushButton("Mark Pending")
        self.export_button = QPushButton("Export CSV…")
        self.mark_remitted_button.clicked.connect(lambda: self._set_selected_status("remitted"))
        self.mark_pending_button.clicked.connect(lambda: self._set_selected_status("pending"))
        self.export_button.clicked.connect(self._on_export)

        actions = QHBoxLayout()
        actions.addWidget(self.mark_remitted_button)
        actions.addWidget(self.mark_pending_button)
        actions.addStretch(1)
        actions.addWidget(self.export_button)

        self._note = QLabel()
        self._note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(selectors)
        layout.addWidget(self.table)
        layout.addLayout(actions)
        layout.addWidget(self._note)

        self.refresh()

    def _select_default_frequency(self) -> None:
        """Preselect the frequency from the employer's RQ remitter type, else monthly."""
        employer = get_employer(db_path=self._db_path)
        default: RqRemitterFrequency = MONTHLY
        if employer is not None:
            try:
                default = resolve_rq_frequency(employer.rq_remitter_type)
            except UnsupportedRqRemitterFrequencyError:
                default = MONTHLY
        index = self.frequency_combo.findData(default)
        if index >= 0:
            self.frequency_combo.setCurrentIndex(index)

    @property
    def _frequency(self) -> RqRemitterFrequency:
        """The currently selected RQ remitter frequency."""
        value = self.frequency_combo.currentData()
        return value if value in _FREQUENCY_VALUES else MONTHLY

    def refresh(self) -> None:
        """Recompute the selected year's RQ remittances and reload the table."""
        tax_year = self.year_spin.value()
        self._summaries = refresh_rq_remittances(
            tax_year,
            self._frequency,
            include_imported=self.include_imported_check.isChecked(),
            db_path=self._db_path,
        )
        self._model.removeRows(0, self._model.rowCount())
        for summary in self._summaries:
            self._append_row(summary)
        fit_table_columns(self.table)
        self._update_note()

    def _update_note(self) -> None:
        """Set the footer note, prepending the FSS-unset prompt when no rate is set."""
        fss_rate = load_app_settings(db_path=self._db_path).fss_rate
        prefix = "" if fss_rate is not None else _FSS_UNSET_NOTE
        self._note.setText(prefix + _BASE_NOTE)

    def _append_row(self, summary: RqRemittanceSummary) -> None:
        """Append one period as a non-editable, label-tagged table row."""
        qpp = summary.qpp_employee + summary.qpp_employer
        qpp2 = summary.qpp2_employee + summary.qpp2_employer
        qpip = summary.qpip_employee + summary.qpip_employer

        label_item = QStandardItem(summary.period.label)
        label_item.setData(summary.period.label, _LABEL_ROLE)
        row = [
            label_item,
            QStandardItem(summary.period.due_date.isoformat()),
            QStandardItem(f"{summary.quebec_income_tax:.2f}"),
            QStandardItem(f"{qpp:.2f}"),
            QStandardItem(f"{qpp2:.2f}"),
            QStandardItem(f"{qpip:.2f}"),
            QStandardItem(f"{summary.fss:.2f}"),
            QStandardItem(f"{summary.total_remittance:.2f}"),
            QStandardItem(str(summary.run_count)),
            QStandardItem(summary.status),
        ]
        self._model.appendRow(row)

    def _selected_period_label(self) -> str | None:
        """Return the period label of the selected row, or ``None`` if no row."""
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            return None
        item = self._model.item(indexes[0].row(), 0)
        value = item.data(_LABEL_ROLE)
        return str(value) if value is not None else None

    def _set_selected_status(self, status: str) -> None:
        """Set the selected period's status and refresh the table."""
        label = self._selected_period_label()
        if label is None:
            QMessageBox.information(self, "Quebec Remittances", "Select a remittance period first.")
            return
        set_rq_remittance_status(self.year_spin.value(), label, status, db_path=self._db_path)
        self.refresh()
        # Announce the change so other open panels refresh live.
        get_event_bus().remittance_changed.emit()

    def _on_export(self) -> None:
        """Export the current period summaries to a CSV file chosen by the operator."""
        if not self._summaries:
            QMessageBox.information(
                self,
                "Export Quebec remittances",
                "There are no Quebec remittances to export for this year.",
            )
            return
        default_name = f"rq-remittances-{self.year_spin.value()}.csv"
        path_str, _selected = QFileDialog.getSaveFileName(
            self, "Export Quebec remittances", default_name, "CSV files (*.csv)"
        )
        if not path_str:
            return
        self._export_csv(Path(path_str))
        _logger.info(
            "rq_remittances_exported",
            tax_year=self.year_spin.value(),
            frequency=self._frequency,
            period_count=len(self._summaries),
        )
        QMessageBox.information(
            self, "Export Quebec remittances", f"Exported {len(self._summaries)} period(s)."
        )

    def _export_csv(self, path: Path) -> None:
        """Write the current summaries to ``path`` as a CSV recap (TPZ-1015.R)."""
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(_CSV_HEADERS)
            for summary in self._summaries:
                writer.writerow(
                    [
                        summary.period.label,
                        summary.period.due_date.isoformat(),
                        f"{summary.quebec_income_tax:.2f}",
                        f"{summary.qpp_employee:.2f}",
                        f"{summary.qpp_employer:.2f}",
                        f"{summary.qpp2_employee:.2f}",
                        f"{summary.qpp2_employer:.2f}",
                        f"{summary.qpip_employee:.2f}",
                        f"{summary.qpip_employer:.2f}",
                        f"{summary.fss:.2f}",
                        f"{summary.total_remittance:.2f}",
                        summary.run_count,
                        summary.line_count,
                        summary.status,
                    ]
                )
