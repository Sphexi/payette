# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The remittance tracker view.

A modeless workspace panel presenting the employer's source-deduction remittances
for a tax year, one row per remittance period, in a
:class:`~PySide6.QtWidgets.QTableView`. Each row shows the period, its CRA due
date, the income-tax / CPP / CPP2 / EI totals (employee **plus** employer),
the total owed, and a pending/remitted status the operator can toggle. The
figures are computed over **finalized native** pay lines only — imported entries
are excluded by default; an *Include imported entries* checkbox opts them
in, adding only their transcribed employee-side figures. The summary is
exportable to CSV for the operator's
records (a PD7A-style recap the operator uses to pay the CRA; the app never
submits or moves money).

The year and frequency selectors drive a read-through recompute
(:func:`payette.services.refresh_remittances`), so the table always reflects the
database. The frequency defaults from the employer's ``remitter_type`` when it
resolves to a supported frequency, else to monthly.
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
from payette.services import (
    MONTHLY,
    QUARTERLY,
    THRESHOLD_1,
    THRESHOLD_2,
    RemittanceSummary,
    RemitterFrequency,
    UnsupportedRemitterFrequencyError,
    get_employer,
    refresh_remittances,
    resolve_frequency,
    set_remittance_status,
)
from payette.ui import help_text
from payette.ui.event_bus import get_event_bus
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns

_logger = get_logger("payette.ui.remittance_view")

# Column headers. The CPP/CPP2/EI columns are employee + employer combined —
# what is actually remitted for the period.
_HEADERS: tuple[str, ...] = (
    "Period",
    "Due date",
    "Income tax",
    "CPP",
    "CPP2",
    "EI",
    "Total owed",
    "Runs",
    "Status",
)

# The full CSV export header — the employee/employer split is broken out here so
# the exported recap reconciles against the CRA PD7A.
_CSV_HEADERS: tuple[str, ...] = (
    "Period",
    "Due date",
    "Income tax",
    "CPP (employee)",
    "CPP (employer)",
    "CPP2 (employee)",
    "CPP2 (employer)",
    "EI (employee)",
    "EI (employer)",
    "Total owed",
    "Runs",
    "Lines",
    "Status",
)

# The Qt.ItemDataRole under which each row stores its period label (on column 0).
_LABEL_ROLE = int(Qt.ItemDataRole.UserRole)

# The remitter frequencies offered in the selector, label -> value.
_FREQUENCY_CHOICES: tuple[tuple[str, RemitterFrequency], ...] = (
    ("Monthly (regular)", MONTHLY),
    ("Quarterly", QUARTERLY),
    ("Accelerated — Threshold 1", THRESHOLD_1),
    ("Accelerated — Threshold 2", THRESHOLD_2),
)


class RemittanceView(WorkspacePanel):
    """Modeless workspace panel listing per-period remittances with status tracking."""

    PANEL_ID = "remittances"
    PANEL_TITLE = "Remittances (CRA)"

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
        self._summaries: list[RemittanceSummary] = []
        self.resize(880, 460)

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

        # Opt-in: include imported (historical) entries. Off by default so the
        # native-only behaviour reasserts each time the view opens.
        self.include_imported_check = QCheckBox("Include imported entries")
        self.include_imported_check.setToolTip(help_text.REMITTANCE["include_imported"])
        self.include_imported_check.toggled.connect(lambda _checked: self.refresh())

        selectors = QHBoxLayout()
        selectors.addWidget(QLabel("Tax year:"))
        selectors.addWidget(self.year_spin)
        selectors.addSpacing(16)
        selectors.addWidget(QLabel("Remitter frequency:"))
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

        self._note = QLabel(
            "Totals cover finalized native pay runs only; imported entries are excluded "
            "unless 'Include imported entries' is ticked (they then add their transcribed "
            "figures; imported lines carry no employer CPP/EI portions). "
            "Due dates already roll to the next business day when the statutory date falls "
            "on a weekend or CRA-recognized public holiday (T4001). Accelerated Threshold 1 "
            "(twice monthly) and Threshold 2 (four periods/month, due the 3rd working day "
            "after each) apply to employers whose average monthly withholding places them in "
            "that tier — set the remitter type on the employer profile."
        )
        self._note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(selectors)
        layout.addWidget(self.table)
        layout.addLayout(actions)
        layout.addWidget(self._note)

        self.refresh()

    def _select_default_frequency(self) -> None:
        """Preselect the frequency from the employer's remitter type, else monthly."""
        employer = get_employer(db_path=self._db_path)
        default: RemitterFrequency = MONTHLY
        if employer is not None:
            try:
                default = resolve_frequency(employer.remitter_type)
            except UnsupportedRemitterFrequencyError:
                default = MONTHLY
        index = self.frequency_combo.findData(default)
        if index >= 0:
            self.frequency_combo.setCurrentIndex(index)

    @property
    def _frequency(self) -> RemitterFrequency:
        """The currently selected remitter frequency."""
        value = self.frequency_combo.currentData()
        # currentData is the RemitterFrequency stored on the item.
        return value if value in (MONTHLY, QUARTERLY) else MONTHLY

    def refresh(self) -> None:
        """Recompute the selected year's remittances and reload the table."""
        tax_year = self.year_spin.value()
        self._summaries = refresh_remittances(
            tax_year,
            self._frequency,
            include_imported=self.include_imported_check.isChecked(),
            db_path=self._db_path,
        )
        self._model.removeRows(0, self._model.rowCount())
        for summary in self._summaries:
            self._append_row(summary)
        fit_table_columns(self.table)

    def _append_row(self, summary: RemittanceSummary) -> None:
        """Append one period as a non-editable, label-tagged table row."""
        cpp = summary.cpp_employee + summary.cpp_employer
        cpp2 = summary.cpp2_employee + summary.cpp2_employer
        ei = summary.ei_employee + summary.ei_employer

        label_item = QStandardItem(summary.period.label)
        label_item.setData(summary.period.label, _LABEL_ROLE)
        row = [
            label_item,
            QStandardItem(summary.period.due_date.isoformat()),
            QStandardItem(f"{summary.total_tax:.2f}"),
            QStandardItem(f"{cpp:.2f}"),
            QStandardItem(f"{cpp2:.2f}"),
            QStandardItem(f"{ei:.2f}"),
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
            QMessageBox.information(self, "Remittances", "Select a remittance period first.")
            return
        set_remittance_status(self.year_spin.value(), label, status, db_path=self._db_path)
        self.refresh()
        # Announce the change so other open panels (e.g. the dashboard's
        # remittance tile) refresh live.
        get_event_bus().remittance_changed.emit()

    def _on_export(self) -> None:
        """Export the current period summaries to a CSV file chosen by the operator."""
        if not self._summaries:
            QMessageBox.information(
                self, "Export remittances", "There are no remittances to export for this year."
            )
            return
        default_name = f"remittances-{self.year_spin.value()}.csv"
        path_str, _selected = QFileDialog.getSaveFileName(
            self, "Export remittances", default_name, "CSV files (*.csv)"
        )
        if not path_str:
            return
        self._export_csv(Path(path_str))
        _logger.info(
            "remittances_exported",
            tax_year=self.year_spin.value(),
            frequency=self._frequency,
            period_count=len(self._summaries),
        )
        QMessageBox.information(
            self, "Export remittances", f"Exported {len(self._summaries)} period(s)."
        )

    def _export_csv(self, path: Path) -> None:
        """Write the current summaries to ``path`` as a CSV recap."""
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(_CSV_HEADERS)
            for summary in self._summaries:
                writer.writerow(
                    [
                        summary.period.label,
                        summary.period.due_date.isoformat(),
                        f"{summary.total_tax:.2f}",
                        f"{summary.cpp_employee:.2f}",
                        f"{summary.cpp_employer:.2f}",
                        f"{summary.cpp2_employee:.2f}",
                        f"{summary.cpp2_employer:.2f}",
                        f"{summary.ei_employee:.2f}",
                        f"{summary.ei_employer:.2f}",
                        f"{summary.total_remittance:.2f}",
                        summary.run_count,
                        summary.line_count,
                        summary.status,
                    ]
                )
