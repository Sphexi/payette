# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Reusable KPI tile widget for the workspace panels.

A :class:`StatTile` is a small themed card: a muted caption, a large value, and an
optional sub-line. It reads its colors from the current theme
(:mod:`payette.ui.theme`) at :meth:`apply_theme` time, so tiles restyle correctly
when the operator switches themes. No data logic lives here — panels compute the
strings and push them in via :meth:`set_value`.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QLabel, QSizePolicy, QVBoxLayout

from payette.ui.theme import current_theme

# Value-emphasis modes → which theme token colors the value text.
EMPHASIS_NORMAL = "normal"
EMPHASIS_ACCENT = "accent"
EMPHASIS_ERROR = "error"
EMPHASIS_MUTED = "muted"


class StatTile(QFrame):
    """A themed KPI card: caption, big value, optional sub-line.

    Attributes are set through :meth:`set_value`; colors are applied from the
    current theme through :meth:`apply_theme` (called on construction and whenever
    the owning panel refreshes).
    """

    def __init__(self, caption: str, parent: QFrame | None = None) -> None:
        """Build the tile with a fixed caption.

        Args:
            caption: The muted label above the value (e.g. ``"YTD gross"``).
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setObjectName("statTile")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self._emphasis = EMPHASIS_NORMAL

        self._caption_label = QLabel(caption)
        self._value_label = QLabel("—")
        self._sub_label = QLabel("")
        self._value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._sub_label.setWordWrap(True)

        font = self._value_label.font()
        font.setPointSize(max(font.pointSize() + 6, 16))
        font.setBold(True)
        self._value_label.setFont(font)

        caption_font = self._caption_label.font()
        caption_font.setCapitalization(QFont.Capitalization.AllUppercase)
        caption_font.setPointSize(max(caption_font.pointSize() - 1, 7))
        self._caption_label.setFont(caption_font)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(2)
        layout.addWidget(self._caption_label)
        layout.addWidget(self._value_label)
        layout.addWidget(self._sub_label)

        self.apply_theme()

    def set_value(
        self,
        value: str,
        *,
        sub: str = "",
        emphasis: str = EMPHASIS_NORMAL,
    ) -> None:
        """Set the tile's value, optional sub-line, and value emphasis.

        Args:
            value: The main value string (panels format money/dates themselves).
            sub: An optional smaller line under the value (blank hides it).
            emphasis: One of :data:`EMPHASIS_NORMAL`, :data:`EMPHASIS_ACCENT`,
                :data:`EMPHASIS_ERROR`, or :data:`EMPHASIS_MUTED` — selects the
                theme token that colors the value.
        """
        self._value_label.setText(value)
        self._sub_label.setText(sub)
        self._sub_label.setVisible(bool(sub))
        self._emphasis = emphasis
        self.apply_theme()

    def value_text(self) -> str:
        """Return the current value string (used by tests)."""
        return self._value_label.text()

    def apply_theme(self) -> None:
        """Restyle the tile from the current theme's tokens."""
        theme = current_theme()
        value_color = {
            EMPHASIS_NORMAL: theme.window_text,
            EMPHASIS_ACCENT: theme.accent,
            EMPHASIS_ERROR: theme.error,
            EMPHASIS_MUTED: theme.hint,
        }.get(self._emphasis, theme.window_text)

        self.setStyleSheet(
            f"QFrame#statTile {{ background-color: {theme.group_row_bg}; "
            f"border: 1px solid {theme.alternate_base}; border-radius: 6px; }}"
        )
        self._caption_label.setStyleSheet(f"color: {theme.hint};")
        self._value_label.setStyleSheet(f"color: {value_color};")
        self._sub_label.setStyleSheet(f"color: {theme.hint};")
