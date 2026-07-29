# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared helpers for the core-data dialogs.

Small utilities reused by the employer, employee, and settings forms: building a
province combo box, reading a line edit as an optional (``None`` when blank)
string, and rendering a Pydantic ``ValidationError`` into an operator-readable
message. Kept private to the ``dialogs`` package (leading underscore) — these are
form plumbing, not part of any public API.
"""

from __future__ import annotations

from pydantic import ValidationError
from PySide6.QtWidgets import QComboBox, QDialog, QLineEdit, QScrollArea, QWidget

from payette.engine.interface import SUPPORTED_PROVINCES

# Sentinel label/data for "no province selected" in a province combo box.
_BLANK_LABEL = "—"


def province_combo(parent: QWidget | None = None, *, include_blank: bool = True) -> QComboBox:
    """Return a combo box of the supported provinces (incl. Quebec).

    Args:
        parent: Optional parent widget.
        include_blank: When ``True``, prepend a blank entry (its item data is an
            empty string) so the field can be left unset.

    Returns:
        A configured :class:`~PySide6.QtWidgets.QComboBox`. Each province item's
        data is its two-letter code; the blank item's data is ``""``.
    """
    combo = QComboBox(parent)
    if include_blank:
        combo.addItem(_BLANK_LABEL, "")
    for code in SUPPORTED_PROVINCES:
        combo.addItem(code, code)
    return combo


def set_province(combo: QComboBox, code: str | None) -> None:
    """Select ``code`` in a province combo, or the blank entry when ``None``.

    Args:
        combo: A combo built by :func:`province_combo`.
        code: The province code to select, or ``None``/empty for the blank entry.
    """
    index = combo.findData(code or "")
    combo.setCurrentIndex(index if index >= 0 else 0)


def selected_province(combo: QComboBox) -> str | None:
    """Return the selected province code, or ``None`` when the blank is chosen.

    Args:
        combo: A combo built by :func:`province_combo`.

    Returns:
        The two-letter code, or ``None`` if the blank entry is selected.
    """
    data = combo.currentData()
    return data if data else None


def size_form_dialog(
    dialog: QDialog,
    scroll: QScrollArea,
    *,
    height: int = 640,
    buffer: int = 24,
) -> int:
    """Size a scroll-area form dialog so no field ever needs horizontal scrolling.

    A grouped :class:`QFormLayout` inside a :class:`QScrollArea` collapses to its
    tiny layout minimum unless a width is set, which squeezes the fields and
    forces a horizontal scrollbar. This sets the scroll area's minimum width to
    fit its content — the widest field *and* its label,
    plus the vertical scrollbar extent, the frame, and a small buffer — so the
    modal is at least as wide as its widest row and shows only a *vertical*
    scrollbar. The dialog opens at that width and a comfortable default height.

    Args:
        dialog: The modal dialog to give an initial size.
        scroll: The scroll area wrapping the grouped form; its widget must be set.
        height: The initial dialog height; vertical scrolling handles any overflow.
        buffer: Slack added to the computed width (and again to the opened width)
            so the fields are never edge-to-edge.

    Returns:
        The minimum width applied to the scroll area, so callers/tests can assert
        the no-horizontal-scroll invariant.
    """
    content = scroll.widget()
    content_width = content.sizeHint().width() if content is not None else 0
    frame = 2 * scroll.frameWidth()
    scrollbar = scroll.verticalScrollBar().sizeHint().width()
    width = content_width + frame + scrollbar + buffer
    scroll.setMinimumWidth(width)
    dialog.resize(width + 2 * buffer, height)
    return width


def text_or_none(edit: QLineEdit) -> str | None:
    """Return a line edit's trimmed text, or ``None`` when it is blank.

    Optional string columns store ``NULL`` rather than an empty string, so blank
    fields map to ``None``.

    Args:
        edit: The line edit to read.

    Returns:
        The trimmed text, or ``None`` if empty.
    """
    text = edit.text().strip()
    return text or None


def format_validation_error(exc: ValidationError) -> str:
    """Render a Pydantic ``ValidationError`` as an operator-readable message.

    Produces one bullet per failing field. Field names are shown, but **values
    are never included** — a SIN or other PII must not reach a message box or log
    via a validation error; Payette's own validators already keep values out of
    their messages.

    Args:
        exc: The raised validation error.

    Returns:
        A newline-separated, human-readable summary of the failures.
    """
    lines: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"]) or "(value)"
        message = error["msg"]
        lines.append(f"• {location}: {message}")
    return "\n".join(lines)
