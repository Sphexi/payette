# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""A Social Insurance Number entry widget (sensitive PII).

:class:`SinField` is a ``QLineEdit`` for entering a Canadian SIN. It accepts the
number with or without separating spaces/hyphens and validates it (nine digits +
Luhn check) on read via :func:`payette.models.validators.normalize_sin`, whose
errors never echo the value. The widget itself never logs its contents; the SIN
is PII and must stay out of logs entirely.
"""

from __future__ import annotations

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import QLineEdit, QWidget

from payette.models.validators import normalize_sin

# Accept nine digits with optional single spaces or hyphens between groups. Kept
# permissive (allows partial entry) so typing isn't rejected keystroke by
# keystroke; normalize_sin does the authoritative check on read.
_SIN_PATTERN = QRegularExpression(r"^[0-9\- ]{0,11}$")


class SinField(QLineEdit):
    """A ``QLineEdit`` for a Canadian SIN with validate-on-read semantics.

    Exchanges the SIN with form code through :meth:`value` / :meth:`set_value`.
    :meth:`value` returns the canonical nine-digit string and raises
    ``ValueError`` (with no digits of the SIN in the message) for an invalid
    entry, so the enclosing dialog can surface the error without leaking PII.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the SIN field with its input validator installed.

        Args:
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.setValidator(QRegularExpressionValidator(_SIN_PATTERN, self))
        self.setPlaceholderText("000000000")
        self.setMaxLength(11)

    def value(self) -> str:
        """Return the validated, canonical nine-digit SIN.

        Returns:
            The bare nine-digit SIN string.

        Raises:
            ValueError: If the entry is not a valid SIN. The message contains no
                digits of the SIN.
        """
        return normalize_sin(self.text())

    def set_value(self, sin: str) -> None:
        """Display a stored SIN.

        Args:
            sin: The (already canonical) nine-digit SIN to show.
        """
        self.setText(sin)
