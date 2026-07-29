# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The source-deduction remittance domain model.

A remittance is the amount of source deductions the employer owes the CRA for a
single **remittance period** — the sum, over the finalized native pay lines paid
in that period, of the income tax withheld plus the employee **and** employer
CPP, CPP2, and EI. Imported (transcribed historical)
lines are excluded by default — those periods were already remitted.

This module defines the Pydantic v2 :class:`Remittance` model mirroring the
``remittance`` table. The period/frequency arithmetic (which pay dates fall in a
period and when the remittance is due) lives in
:mod:`payette.services.remittances`; the table simply records one row per
``(tax_year, period_label)`` so the operator's ``status`` mark (pending /
remitted) persists across recomputation.

The model is frozen; monetary fields are :class:`~decimal.Decimal`,
stored as canonical decimal TEXT in SQLite. ``id`` is ``None`` before insertion.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator

# The remittance-tracking statuses. ``pending`` is the default for a freshly
# computed period; the operator marks a period ``remitted`` once they have paid
# the CRA (the app never moves money).
REMITTANCE_STATUSES: tuple[str, ...] = ("pending", "remitted")


class Remittance(BaseModel):
    """One remittance period's owed source deductions (one ``remittance`` row).

    Mirrors the ``remittance`` table. The employee/employer split is kept for the
    PD7A-style summary the operator uses to pay the CRA: income tax has no
    employer portion; CPP/CPP2 employer equals the employee amount; EI employer is
    the employee premium times 1.4. :attr:`total_remittance` is the sum of
    all seven components. The model is frozen.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        tax_year: The calendar year the period falls in.
        period_label: The period identifier, unique within a tax year
            (e.g. ``"2026-03"`` for a monthly remitter, ``"2026-Q1"`` quarterly).
        due_date: The CRA remittance due date for the period.
        total_tax: Total federal + provincial income tax withheld in the period.
        cpp_employee: Total employee CPP contributions.
        cpp_employer: Total employer CPP contributions (equals ``cpp_employee``).
        cpp2_employee: Total employee CPP2 contributions.
        cpp2_employer: Total employer CPP2 contributions (equals ``cpp2_employee``).
        ei_employee: Total employee EI premiums.
        ei_employer: Total employer EI premiums (employee premium x 1.4).
        total_remittance: Sum of the seven amounts above — the amount owed.
        status: ``"pending"`` or ``"remitted"`` (operator-set tracking flag).
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    tax_year: int
    period_label: str
    due_date: date
    total_tax: Decimal
    cpp_employee: Decimal
    cpp_employer: Decimal
    cpp2_employee: Decimal
    cpp2_employer: Decimal
    ei_employee: Decimal
    ei_employer: Decimal
    total_remittance: Decimal
    status: str = "pending"

    @field_validator("status")
    @classmethod
    def _status_valid(cls, value: str) -> str:
        """Reject a status outside the tracked set."""
        if value not in REMITTANCE_STATUSES:
            raise ValueError(f"status must be one of {', '.join(REMITTANCE_STATUSES)}")
        return value

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Remittance:
        """Build a :class:`Remittance` from a ``remittance`` result row."""
        return cls(**dict(row))
