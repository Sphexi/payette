# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared configuration for every data table in the app.

House rule: **every table in the app allows the operator to
resize its columns.** Left as ``QHeaderView.ResizeMode.Stretch`` or
``ResizeToContents`` the columns are locked — squeezed to fill or fitted snugly to
content — and can't be dragged, so a money column exactly as wide as ``0.00``
clips the moment a real value appears.

:func:`configure_table` sets a table to interactive (drag-to-resize) columns with
left-aligned headers; :func:`fit_table_columns`, called after the model is
populated, gives each column a comfortable default width (its content plus a
little padding) while keeping it resizable. Wide box/number grids scroll
horizontally when they don't fit; short lists can pass ``fill=True`` to stretch
their last column into any spare width.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHeaderView, QTableView, QTableWidget

# Pixels added to each content-sized column so values are never edge-to-edge and
# have room to grow a little before the operator needs to drag the column wider.
_COLUMN_PADDING = 24

# Floor for a single column's width, so a very short header/value can't collapse
# the column to a sliver that is hard to grab and drag.
_MIN_SECTION = 44


def configure_table(table: QTableView | QTableWidget, *, fill: bool = False) -> None:
    """Make every column of a data table operator-resizable.

    Sets the horizontal header to interactive (drag-to-resize) sizing, left-aligns
    the labels (so a narrow column shows the START of its title, not a clipped
    centre), and applies a minimum column width. Call :func:`fit_table_columns`
    after (re)populating the model to give each column a sensible default width.

    Args:
        table: The table view/widget to configure.
        fill: When ``True`` the last column stretches to absorb any spare width —
            for a short list that should fill its window. Leave ``False`` for a
            wide grid that should scroll (every column then stays independently
            resizable).
    """
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    header.setStretchLastSection(fill)
    header.setMinimumSectionSize(_MIN_SECTION)


def fit_table_columns(table: QTableView | QTableWidget, *, padding: int = _COLUMN_PADDING) -> None:
    """Size each column to its content plus padding, keeping columns resizable.

    :meth:`QTableView.resizeColumnsToContents` fits a column snugly to its widest
    value, which is too tight (a column exactly as wide as ``0.00``).
    This widens each column by a fixed padding so values have breathing room and a
    slightly larger value still fits; under the interactive mode set by
    :func:`configure_table` the operator can still drag any column narrower or
    wider. Call after the model is (re)populated.

    Args:
        table: The table whose columns to size to their contents.
        padding: Extra pixels added to every column beyond its snug content width.
    """
    table.resizeColumnsToContents()
    header = table.horizontalHeader()
    for column in range(header.count()):
        header.resizeSection(column, header.sectionSize(column) + padding)
