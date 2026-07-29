# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""File-based import dialog: generic CSV and QuickBooks Journal.

Drives the two file-import paths. The operator chooses a file (Qt file dialog);
the parse runs **on a worker thread** so the UI stays responsive on large files;
the result is shown as a count plus a per-row error table (each error carries its
1-based file line number). When the file parses cleanly the operator can import
it:

* **CSV** -> a finalized ``csv`` batch (its lines are complete).
* **QuickBooks** -> a **draft** ``quickbooks`` batch (the Journal export carries
  no CPP/EI/tax split); the dialog then offers to open the completion editor so
  the operator splits the lumped withholding before finalizing.

Multi-year files are split into one batch per tax year
(:func:`payette.services.imports.create_import_batches`). The dialog is thin: all
parsing and persistence live in :mod:`payette.imports` and
:mod:`payette.services.imports`.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QThreadPool, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.imports.csv_importer import parse_csv
from payette.imports.quickbooks import parse_journal_xlsx
from payette.logging import get_logger
from payette.models.imports import ParseResult
from payette.services import ImportServiceError, create_import_batches, list_employees
from payette.ui.dialogs.complete_import_dialog import CompleteImportDialog
from payette.ui.table_utils import configure_table, fit_table_columns
from payette.ui.workers import Worker

_logger = get_logger("payette.ui.import_file_dialog")

# The two import kinds, with their file dialog filter and source label.
_KIND_CSV = "csv"
_KIND_QUICKBOOKS = "quickbooks"
_KIND_TITLE = {_KIND_CSV: "Import from CSV", _KIND_QUICKBOOKS: "Import from QuickBooks"}
_KIND_FILTER = {_KIND_CSV: "CSV files (*.csv)", _KIND_QUICKBOOKS: "Excel files (*.xlsx)"}


class ImportFileDialog(QDialog):
    """Modal dialog to parse and import a CSV or QuickBooks Journal file."""

    #: Emitted once a chosen file has been parsed and the UI updated (test hook).
    parseFinished = Signal(object)  # noqa: N815 - Qt-style signal name

    def __init__(
        self,
        kind: str,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the import surface for ``kind`` (``"csv"`` or ``"quickbooks"``).

        Args:
            kind: Which import path this dialog drives.
            parent: Optional parent widget.
            db_path: Optional database target for the service calls. Defaults to
                the configured database.
        """
        if kind not in _KIND_TITLE:
            raise ValueError(f"Unknown import kind {kind!r}")
        super().__init__(parent)
        self._kind = kind
        self._db_path = db_path
        self._path: Path | None = None
        self._result: ParseResult | None = None
        self._worker: Worker | None = None

        self.setWindowTitle(_KIND_TITLE[kind])
        self.setModal(True)
        self.resize(720, 460)

        self.choose_button = QPushButton("Choose file…")
        self.choose_button.clicked.connect(self._on_choose)
        self.file_label = QLabel("No file chosen.")
        self.summary_label = QLabel("")

        self.errors_model = QStandardItemModel(self)
        self.errors_model.setHorizontalHeaderLabels(["Row", "Problem"])
        self.errors_table = QTableView()
        self.errors_table.setModel(self.errors_model)
        self.errors_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.errors_table.verticalHeader().setVisible(False)
        # Resizable columns filling the width (all tables resize).
        configure_table(self.errors_table, fill=True)

        self.import_button = QPushButton("Import")
        self.import_button.setEnabled(False)
        self.import_button.clicked.connect(self._on_import)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.reject)

        top = QHBoxLayout()
        top.addWidget(self.choose_button)
        top.addWidget(self.file_label, 1)

        buttons = QHBoxLayout()
        buttons.addWidget(self.import_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.summary_label)
        layout.addWidget(self.errors_table, 1)
        layout.addLayout(buttons)

    # ── File selection & parsing ────────────────────────────────────────────

    def _on_choose(self) -> None:
        """Prompt for a file and start parsing the chosen one."""
        path_str, _ = QFileDialog.getOpenFileName(
            self, _KIND_TITLE[self._kind], "", _KIND_FILTER[self._kind]
        )
        if path_str:
            self.load_file(path_str)

    def load_file(self, path: Path | str) -> None:
        """Parse ``path`` on a worker thread and show the result.

        Exposed (separately from the file dialog) so it can be driven directly in
        tests. Building the employee lookup happens here on the GUI thread; only
        the file parse runs on the worker.

        Args:
            path: The CSV or ``.xlsx`` file to parse.
        """
        self._path = Path(path)
        self._result = None
        self.import_button.setEnabled(False)
        self.file_label.setText(str(self._path))
        self.summary_label.setText("Parsing…")
        self.errors_model.removeRows(0, self.errors_model.rowCount())

        parser = self._make_parser()
        worker = Worker(parser, self._path)
        worker.signals.finished.connect(self._on_parsed)
        worker.signals.error.connect(self._on_parse_error)
        self._worker = worker  # keep alive until a terminal signal fires
        QThreadPool.globalInstance().start(worker)

    def _make_parser(self) -> Callable[[Path], ParseResult]:
        """Return a no-argument-friendly parser bound to the employee lookup."""
        employees = list(list_employees(db_path=self._db_path))
        if self._kind == _KIND_CSV:
            # employee_number is unique (DB constraint), so no collision handling.
            by_number = {e.employee_number: e.id for e in employees if e.id is not None}
            return lambda path: parse_csv(path, by_number)
        # The QuickBooks Journal export identifies employees only by full name,
        # which is not unique. Detect colliding names and exclude them from the
        # resolvable map so the parser reports them instead of misattributing a
        # paycheque to whichever employee happened to be built last.
        seen: dict[str, int] = {}
        ambiguous: set[str] = set()
        for e in employees:
            if e.id is None:
                continue
            key = e.full_name.strip().lower()
            if key in seen:
                ambiguous.add(key)
            seen[key] = e.id
        by_name = {key: eid for key, eid in seen.items() if key not in ambiguous}
        return lambda path: parse_journal_xlsx(path, by_name, ambiguous)

    def _on_parsed(self, result: object) -> None:
        """Apply a completed parse to the UI (runs on the GUI thread)."""
        self._worker = None
        assert isinstance(result, ParseResult)
        self._result = result
        for error in result.errors:
            self.errors_model.appendRow(
                [
                    _readonly_item(str(error.row_number)),
                    _readonly_item(error.message),
                ]
            )
        fit_table_columns(self.errors_table)
        self.summary_label.setText(
            f"{len(result.lines)} line(s) parsed, {len(result.errors)} error(s)."
        )
        self.import_button.setEnabled(result.ok and bool(result.lines))
        self.parseFinished.emit(result)

    def _on_parse_error(self, message: str) -> None:
        """Report a parser failure (e.g. an unreadable file)."""
        self._worker = None
        self._result = None
        self.summary_label.setText("Could not read the file.")
        QMessageBox.warning(self, _KIND_TITLE[self._kind], f"Could not read the file:\n{message}")
        self.parseFinished.emit(None)

    # ── Import ──────────────────────────────────────────────────────────────

    def _on_import(self) -> None:
        """Create batch(es) from the parsed lines, per this dialog's kind."""
        if self._result is None or not self._result.ok or not self._result.lines:
            return
        finalize = self._kind == _KIND_CSV
        notes = self._path.name if self._path is not None else None
        try:
            batches = create_import_batches(
                source=self._kind,
                lines=self._result.lines,
                notes=notes,
                finalize=finalize,
                db_path=self._db_path,
            )
        except ImportServiceError as exc:
            QMessageBox.warning(self, _KIND_TITLE[self._kind], str(exc))
            return

        total = sum(batch.row_count for batch in batches)
        years = ", ".join(str(batch.tax_year) for batch in batches)
        _logger.info(
            "file_import_completed",
            kind=self._kind,
            batches=len(batches),
            rows=total,
            finalized=finalize,
        )

        if finalize:
            QMessageBox.information(
                self,
                _KIND_TITLE[self._kind],
                f"Imported {total} line(s) across tax year(s) {years}.",
            )
            self.accept()
            return

        # QuickBooks: drafts need the withholding split completed before finalizing.
        answer = QMessageBox.question(
            self,
            _KIND_TITLE[self._kind],
            f"Imported {total} draft line(s) across tax year(s) {years}.\n\n"
            "The QuickBooks export has no CPP/EI/tax split. Complete the split now?",
        )
        if answer == QMessageBox.StandardButton.Yes:
            for batch in batches:
                if batch.id is not None:
                    CompleteImportDialog(batch.id, self, db_path=self._db_path).exec()
        self.accept()


def _readonly_item(text: str) -> QStandardItem:
    """Return a non-editable table item."""
    item = QStandardItem(text)
    item.setEditable(False)
    return item
