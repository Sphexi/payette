# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""A Decimal-safe money entry widget.

:class:`MoneyField` is a thin ``QLineEdit`` subclass for entering monetary
amounts. It restricts typing to a money-like pattern and exchanges values with
form code as :class:`~decimal.Decimal` — never ``float`` — so money never
round-trips through binary floating point anywhere in the UI.

The field is intentionally forgiving on input (accepts an optional leading ``$``
and thousands separators, which :func:`payette.models.validators.parse_money`
strips) and canonical on output (:meth:`value` returns a two-decimal
``Decimal``; :meth:`set_value` renders one).
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from PySide6.QtCore import QRegularExpression
from PySide6.QtGui import QRegularExpressionValidator
from PySide6.QtWidgets import QLineEdit, QWidget

from payette.models.validators import parse_money

# Two-decimal money quantum for display/return canonicalisation.
_CENT = Decimal("0.01")

# Permit only money-like input: optional whitespace/$, digits with optional
# thousands separators, and up to two decimal places. Deliberately permissive so
# partially-typed values (e.g. "12." mid-edit) are not rejected keystroke by
# keystroke; parse_money enforces validity on read.
_MONEY_PATTERN = QRegularExpression(r"^\s*\$?\s*\d{0,3}(,?\d{3})*(\.\d{0,2})?\s*$")


class MoneyField(QLineEdit):
    """A ``QLineEdit`` that enters and returns monetary amounts as ``Decimal``.

    Values are exchanged with form code through :meth:`value` / :meth:`set_value`
    as :class:`~decimal.Decimal`. Input is constrained to a money-like pattern by
    a validator; final validation happens in :meth:`value`, which raises
    ``ValueError`` for blank or malformed input so the enclosing dialog can report
    the error next to the field.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        """Create the money field with its input validator installed.

        Args:
            parent: Optional parent widget.
        """
        super().__init__(parent)
        self.setValidator(QRegularExpressionValidator(_MONEY_PATTERN, self))
        self.setPlaceholderText("0.00")

    def value(self) -> Decimal:
        """Return the entered amount as a two-decimal ``Decimal``.

        Returns:
            The amount rounded to the nearest cent (round half up).

        Raises:
            ValueError: If the field is blank or does not parse as a number.
        """
        return parse_money(self.text()).quantize(_CENT, rounding=ROUND_HALF_UP)

    def value_or(self, default: Decimal) -> Decimal:
        """Return :meth:`value`, or ``default`` when the field is blank.

        A blank optional money field (e.g. additional tax) means "use the
        default" rather than an error.

        Args:
            default: The value to return when the field is empty.

        Returns:
            The parsed amount, or ``default`` if the field holds no text.

        Raises:
            ValueError: If the field is non-empty but does not parse.
        """
        if self.text().strip() == "":
            return default
        return self.value()

    def set_value(self, amount: Decimal) -> None:
        """Display ``amount`` canonically with two decimal places.

        Args:
            amount: The amount to show in the field.
        """
        self.setText(str(amount.quantize(_CENT, rounding=ROUND_HALF_UP)))
