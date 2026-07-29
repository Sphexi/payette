# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared Qt rendering + export helpers for the report views.

Every report is assembled by the backend into a single presentation-neutral
:class:`~payette.output.reports.ReportTable` (title, typed columns, styled rows).
This module turns that one structure into an on-screen
:class:`~PySide6.QtGui.QStandardItemModel` and drives the uniform export picker —
so the table shown in the dialog and every exported file share one source of
truth (the backend's :func:`~payette.output.reports.write_report`).

Two seams are shared by every report dialog:

* :func:`populate_report_model` — render a :class:`ReportTable` into a model,
  reusing :func:`~payette.output.reports.cell_text` for display formatting,
  right-aligning money columns, bolding total/subtotal/balance rows, and shading
  group/section rows.
* :func:`choose_export_target` — a small modal that offers the four export
  formats with any format **not** applicable to the report greyed out (IIF only
  lights up for the journal and general ledger), then a save-path picker.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QLabel,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from payette.output.reports import (
    FORMAT_CSV,
    FORMAT_EXTENSIONS,
    FORMAT_IIF,
    FORMAT_LABELS,
    FORMAT_PDF,
    FORMAT_XLSX,
    ReportTable,
    cell_text,
)
from payette.ui.theme import current_theme

# The full set of export formats in display order. Any format not listed in a
# report's ``table.formats`` is shown greyed out (disabled) so the picker always
# communicates what is and is not available for a given report.
_ALL_FORMATS: tuple[str, ...] = (FORMAT_PDF, FORMAT_CSV, FORMAT_XLSX, FORMAT_IIF)

# Row kinds that get a bold font (numeric roll-ups and balances).
_EMPHASIZED_KINDS: frozenset[str] = frozenset({"total", "subtotal", "balance"})

_ALIGN_RIGHT = int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)


def _group_brush() -> QBrush:
    """Return the shading brush for group/section rows in the current theme.

    Read from :func:`~payette.ui.theme.current_theme` at populate time (rather
    than a module constant) so the report picks up the active theme's
    ``group_row_bg`` token instead of a hard-coded color.
    """
    return QBrush(QColor(current_theme().group_row_bg))


def populate_report_model(model: QStandardItemModel, table: ReportTable) -> None:
    """Render a :class:`ReportTable` into a :class:`QStandardItemModel`.

    Clears the model, sets the header from the table's columns, and appends one
    non-editable row of items per report row. Money columns are right-aligned via
    :func:`~payette.output.reports.cell_text`; ``total``/``subtotal``/``balance``
    rows are bold; ``group`` rows are bold and shaded.

    Args:
        model: The model to (re)populate. Its existing contents are cleared.
        table: The assembled report table to render.
    """
    model.clear()
    model.setHorizontalHeaderLabels([column.header for column in table.columns])
    group_brush = _group_brush()
    for row in table.rows:
        emphasize = row.kind in _EMPHASIZED_KINDS
        is_group = row.kind == "group"
        items: list[QStandardItem] = []
        for value, column in zip(row.cells, table.columns, strict=True):
            item = QStandardItem(cell_text(value, column))
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if column.is_money:
                item.setTextAlignment(Qt.AlignmentFlag(_ALIGN_RIGHT))
            if emphasize or is_group:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            if is_group:
                item.setBackground(group_brush)
            items.append(item)
        model.appendRow(items)


class FormatPickerDialog(QDialog):
    """Modal picker choosing one export format, greying out inapplicable ones.

    All four formats (PDF, CSV, XLSX, IIF) are always shown so the operator can
    see the full menu; a format not present in the report's ``formats`` is shown
    disabled (IIF, for example, is only enabled for the journal and general
    ledger). The first applicable format is preselected.
    """

    def __init__(self, parent: QWidget | None, table: ReportTable) -> None:
        """Build the format radio list from the table's applicable formats.

        Args:
            parent: Optional parent widget.
            table: The report whose ``formats`` decide which choices are enabled.
        """
        super().__init__(parent)
        self.setWindowTitle("Export report")
        self.setModal(True)
        self._buttons: dict[str, QRadioButton] = {}
        self._group = QButtonGroup(self)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Export “{table.title}” as:"))
        first_enabled: QRadioButton | None = None
        for fmt in _ALL_FORMATS:
            button = QRadioButton(FORMAT_LABELS[fmt])
            applicable = fmt in table.formats
            button.setEnabled(applicable)
            if not applicable:
                button.setToolTip("Not available for this report.")
            self._group.addButton(button)
            self._buttons[fmt] = button
            layout.addWidget(button)
            if applicable and first_enabled is None:
                first_enabled = button
        if first_enabled is not None:
            first_enabled.setChecked(True)

        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

    def selected_format(self) -> str | None:
        """Return the chosen format identifier, or ``None`` if none is selected."""
        for fmt, button in self._buttons.items():
            if button.isChecked():
                return fmt
        return None  # pragma: no cover - a format is always preselected


def _default_filename(table: ReportTable, fmt: str) -> str:
    """Build a filesystem-friendly default filename from the report title."""
    stem = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in table.title)
    stem = "_".join(stem.split()).strip("_") or "report"
    return f"{stem}{FORMAT_EXTENSIONS[fmt]}"


def choose_export_target(parent: QWidget | None, table: ReportTable) -> tuple[str, Path] | None:
    """Prompt for an export format and destination path.

    Shows the :class:`FormatPickerDialog` (inapplicable formats greyed out), then
    a save-file dialog seeded with the chosen format's filter and a default name
    derived from the report title. The caller runs the actual
    :func:`~payette.output.reports.write_report` off the GUI thread.

    Args:
        parent: The dialog's parent widget.
        table: The report to export.

    Returns:
        A ``(format, path)`` pair, or ``None`` if the operator cancelled either
        step.
    """
    picker = FormatPickerDialog(parent, table)
    if picker.exec() != QDialog.DialogCode.Accepted:
        return None
    fmt = picker.selected_format()
    if fmt is None:  # pragma: no cover - a format is always preselected
        return None
    path_str, _selected = QFileDialog.getSaveFileName(
        parent,
        "Export report",
        _default_filename(table, fmt),
        FORMAT_LABELS[fmt],
    )
    if not path_str:
        return None
    return fmt, Path(path_str)
