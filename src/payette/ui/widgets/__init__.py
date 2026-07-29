# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Reusable Qt form-field widgets for Payette dialogs.

Small, self-contained ``QWidget`` subclasses shared across the employer,
employee, and settings forms — a Decimal-safe money entry field and a SIN entry
field that validates on read. Keeping these here means every form applies the
same money/SIN validation rules rather than re-implementing entry
validation per dialog.
"""

from __future__ import annotations

from payette.ui.widgets.money_field import MoneyField
from payette.ui.widgets.sin_field import SinField

__all__ = ["MoneyField", "SinField"]
