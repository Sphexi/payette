# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Revenu Québec periodic-remittance domain model.

The Quebec parallel to :mod:`payette.models.remittance`. An RQ remittance is the
amount an employer with Quebec employees owes **Revenu Québec** for a single
remittance period (form TPZ-1015.R) — the sum, over the finalized native QC pay
lines paid in that period, of:

* Québec income tax withheld (the QC pay line's ``provincial_tax``);
* QPP employee **and** employer (employer QPP = employee QPP, matched);
* QPP2 employee **and** employer (employer QPP2 = employee QPP2, matched);
* QPIP employee **and** employer (each its own rate — stored per line);
* the health-services fund (FSS), an employer-only contribution computed from the
  operator-configured ``fss_rate`` (0 when the rate is unset).

Source: Revenu Québec **TP-1015.G** and the RQ remittance-frequency pages.
Imported (transcribed historical) QC lines are excluded by default —
those periods were already remitted, mirroring the CRA path.

The out-of-scope Quebec contributions (labour-standards / CNT, workforce-skills /
WSDRF, and CNESST) are **not** part of the periodic remittance — CNT/WSDRF are
year-end RL-1-Summary items and CNESST is a separate filing.

The model is frozen; monetary fields are :class:`~decimal.Decimal`,
stored as canonical decimal TEXT in SQLite. ``id`` is ``None`` before insertion.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator

from payette.models.remittance import REMITTANCE_STATUSES

# The RQ remittance-tracking statuses reuse the CRA set: a freshly computed period
# is ``pending``; the operator marks it ``remitted`` once they have paid Revenu
# Québec (the app never moves money).
RQ_REMITTANCE_STATUSES: tuple[str, ...] = REMITTANCE_STATUSES


class RqRemittance(BaseModel):
    """One RQ remittance period's owed amounts (one ``rq_remittance`` row).

    Mirrors the ``rq_remittance`` table. The employee/employer split is kept so the
    operator's TPZ-1015.R-style recap reconciles: Québec income tax has no employer
    portion; QPP/QPP2 employer equals the employee amount; QPIP employer has its own
    rate; FSS is employer-only. :attr:`total_remittance` is the sum of all the
    components. The model is frozen.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        tax_year: The calendar year the period falls in.
        period_label: The period identifier, unique within a tax year
            (e.g. ``"2026-03"`` monthly, ``"2026-Q1"`` quarterly, ``"2026"`` annual).
        due_date: The Revenu Québec remittance due date for the period.
        quebec_income_tax: Total Québec income tax withheld in the period.
        qpp_employee: Total employee QPP contributions.
        qpp_employer: Total employer QPP contributions (equals ``qpp_employee``).
        qpp2_employee: Total employee QPP2 contributions.
        qpp2_employer: Total employer QPP2 contributions (equals ``qpp2_employee``).
        qpip_employee: Total employee QPIP premiums.
        qpip_employer: Total employer QPIP premiums (own rate; stored per line).
        fss: The health-services-fund employer contribution (0 if no rate is set).
        total_remittance: Sum of all the components above — the amount owed.
        status: ``"pending"`` or ``"remitted"`` (operator-set tracking flag).
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    tax_year: int
    period_label: str
    due_date: date
    quebec_income_tax: Decimal
    qpp_employee: Decimal
    qpp_employer: Decimal
    qpp2_employee: Decimal
    qpp2_employer: Decimal
    qpip_employee: Decimal
    qpip_employer: Decimal
    fss: Decimal
    total_remittance: Decimal
    status: str = "pending"

    @field_validator("status")
    @classmethod
    def _status_valid(cls, value: str) -> str:
        """Reject a status outside the tracked set."""
        if value not in RQ_REMITTANCE_STATUSES:
            raise ValueError(f"status must be one of {', '.join(RQ_REMITTANCE_STATUSES)}")
        return value

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> RqRemittance:
        """Build an :class:`RqRemittance` from an ``rq_remittance`` result row."""
        return cls(**dict(row))
