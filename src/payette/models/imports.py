# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Import-batch and imported-line domain models.

Typed, validated representations for the historical/imported-entry paths: the
:class:`ImportBatch` provenance record, the
:class:`ImportedLineInput` value object carrying one transcribed pay line's
figures, and the :class:`RowError` / :class:`ParseResult` pair a file parser
returns so the UI can surface a per-row error report with line numbers.

Imported entries are **transcribed, not recomputed**: the figures are
stored exactly as entered/exported and the calculation engine is never invoked.
The single invariant enforced here is *net reconciliation* — for every imported
line ``net`` must equal ``gross + bonus - Σ deductions`` — so an imported line can
never silently disagree with itself. All monetary fields are
:class:`~decimal.Decimal`.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from payette.engine.interface import SUPPORTED_PAY_PERIODS
from payette.models.validators import finite_money

# The ``import_batch.source`` values matching the schema CHECK constraint.
IMPORT_SOURCES: tuple[str, ...] = ("csv", "quickbooks", "manual")

# The monetary components of an imported line, in the order they contribute to
# the net-reconciliation check.
_LINE_MONEY_FIELDS: tuple[str, ...] = (
    "gross",
    "bonus",
    "federal_tax",
    "provincial_tax",
    "cpp",
    "cpp2",
    "ei",
    "rpp",
    "union_dues",
    "charitable_donations",
    "other_deductions",
    "net",
)


class ImportBatch(BaseModel):
    """One import batch — provenance for a set of imported runs/lines.

    Every import (manual, CSV, or QuickBooks) creates exactly one batch so the
    imported runs it produced can be listed and **reversed as a unit**. The
    model is frozen; ``id`` is ``None`` before the row is inserted.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        source: How the batch was created; one of :data:`IMPORT_SOURCES`.
        tax_year: The calendar tax year the imported figures belong to.
        imported_at: Creation timestamp (UTC ISO-8601 on write).
        row_count: Number of imported lines the batch produced.
        notes: Optional free-text provenance note (e.g. the source filename).
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    source: str
    tax_year: int
    imported_at: datetime
    row_count: int = 0
    notes: str | None = None

    @field_validator("source")
    @classmethod
    def _source_valid(cls, value: str) -> str:
        """Reject a source outside ``csv``/``quickbooks``/``manual``."""
        if value not in IMPORT_SOURCES:
            raise ValueError(f"source must be one of {', '.join(IMPORT_SOURCES)}")
        return value

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ImportBatch:
        """Build an :class:`ImportBatch` from an ``import_batch`` result row."""
        return cls(**dict(row))


class ImportedLineInput(BaseModel):
    """One transcribed pay line for an imported entry.

    Carries the historical figures for a single employee on a single pay date,
    exactly as entered or exported — the engine is not invoked. The
    optional ``period_start``/``period_end``/``pay_period`` let a source that
    knows the pay period supply it (the QuickBooks Journal memo and the manual
    form both do); when absent the import service fills them from the employee's
    configured frequency and the pay date. The model is frozen.

    The one enforced invariant is net reconciliation (see
    :meth:`_net_reconciles`): ``net == gross + bonus - Σ deductions``. Individual
    figures may be negative (a transcribed correction/adjustment), but the line
    must always agree with itself.

    Attributes:
        employee_id: The employee this line is for.
        pay_date: The date the wages were paid (resolves tax year and YTD order).
        period_start: First day of the pay period, if known; else ``None``.
        period_end: Last day of the pay period, if known; else ``None``.
        pay_period: Pay-period frequency (periods/year), if known; else ``None``.
        gross: Base gross remuneration (excludes ``bonus``).
        bonus: Non-periodic (bonus/retroactive) payment.
        federal_tax: Federal income tax withheld. For a QuickBooks *draft* line
            this initially holds the whole lumped withholding, to be re-split by
            the operator before finalizing (the Journal export carries no split).
        provincial_tax: Provincial income tax withheld.
        cpp: Employee CPP contribution.
        cpp2: Employee second-additional CPP (CPP2) contribution.
        ei: Employee EI premium.
        rpp: Registered contribution withheld reducing tax at source (factor
            ``F`` — RPP and/or group RRSP). Only the RPP part is T4 box 20.
        group_rrsp: Portion of :attr:`rpp` that is a group RRSP, excluded from T4
            box 20 (RC4120); ``≤ rpp``. Not a separate deduction (part of ``rpp``).
        union_dues: Union dues withheld.
        charitable_donations: Payroll-deducted charitable donations (T4 box 46).
        other_deductions: Any other deductions withheld.
        net: Net pay actually received.
        cpp_pensionable_earnings: CPP/QPP pensionable base (T4 box 26), or ``None``
            for "same as gross + bonus" (RC4120 non-pensionable-period exclusion).
        ei_insurable_earnings: EI insurable base (T4 box 24), or ``None`` for
            "same as gross + bonus".
    """

    model_config = ConfigDict(frozen=True)

    employee_id: int
    pay_date: date
    period_start: date | None = None
    period_end: date | None = None
    pay_period: int | None = None

    gross: Decimal
    bonus: Decimal = Decimal("0")
    federal_tax: Decimal = Decimal("0")
    provincial_tax: Decimal = Decimal("0")
    cpp: Decimal = Decimal("0")
    cpp2: Decimal = Decimal("0")
    ei: Decimal = Decimal("0")
    rpp: Decimal = Decimal("0")
    group_rrsp: Decimal = Decimal("0")
    union_dues: Decimal = Decimal("0")
    charitable_donations: Decimal = Decimal("0")
    other_deductions: Decimal = Decimal("0")
    net: Decimal
    cpp_pensionable_earnings: Decimal | None = None
    ei_insurable_earnings: Decimal | None = None

    @field_validator(*_LINE_MONEY_FIELDS, "group_rrsp", mode="before")
    @classmethod
    def _finite_money(cls, value: object) -> Decimal:
        """Coerce each money field to a finite ``Decimal`` (never float)."""
        return finite_money(value)

    @field_validator("cpp_pensionable_earnings", "ei_insurable_earnings", mode="before")
    @classmethod
    def _finite_money_or_none(cls, value: object) -> Decimal | None:
        """Coerce a base override to ``Decimal`` (never float); ``None`` passes through."""
        if value is None or value == "":
            return None
        return finite_money(value)

    @field_validator("pay_period")
    @classmethod
    def _pay_period_supported(cls, value: int | None) -> int | None:
        """Reject a pay-period frequency outside the four CRA standard ones."""
        if value is None:
            return None
        if value not in SUPPORTED_PAY_PERIODS:
            raise ValueError(
                f"Unsupported pay period {value!r}; supported: "
                f"{', '.join(str(p) for p in SUPPORTED_PAY_PERIODS)}"
            )
        return value

    @property
    def total_deductions(self) -> Decimal:
        """Sum of all withholdings on this line.

        ``group_rrsp`` is **not** added — it is a reclassification of part of
        ``rpp`` (already counted), not a separate deduction (RC4120 box 20/box 46).
        """
        return (
            self.federal_tax
            + self.provincial_tax
            + self.cpp
            + self.cpp2
            + self.ei
            + self.rpp
            + self.union_dues
            + self.charitable_donations
            + self.other_deductions
        )

    @property
    def expected_net(self) -> Decimal:
        """The net implied by the components: ``gross + bonus - Σ deductions``."""
        return self.gross + self.bonus - self.total_deductions

    @model_validator(mode="after")
    def _net_reconciles(self) -> ImportedLineInput:
        """Enforce ``net == gross + bonus - Σ deductions`` and ``group_rrsp ≤ rpp``.

        Net reconciliation is the transcription invariant; the group-RRSP
        bound keeps T4 box 20 (``rpp - group_rrsp``) non-negative (RC4120).
        """
        if self.rpp * self.group_rrsp < 0 or abs(self.group_rrsp) > abs(self.rpp):
            raise ValueError(
                "group_rrsp must be a same-signed portion of rpp (|group_rrsp| <= |rpp|)"
            )
        if self.net != self.expected_net:
            raise ValueError(
                f"Net {self.net} does not equal gross + bonus - deductions ({self.expected_net})"
            )
        return self


class RowError(BaseModel):
    """One rejected input row from a file parser, for the UI error report.

    Attributes:
        row_number: The 1-based line number in the source file (including the
            header row) so the operator can locate the offending row.
        message: A human-readable reason the row was rejected. Never contains a
            SIN or other sensitive value.
    """

    model_config = ConfigDict(frozen=True)

    row_number: int
    message: str


class ParseResult(BaseModel):
    """The outcome of parsing an import file: valid lines plus per-row errors.

    A parser never raises on a bad row — it collects every failure as a
    :class:`RowError` so the UI can show them all at once with line numbers, and
    the operator decides whether to import the good rows. The import service
    refuses to create a batch while :attr:`errors` is non-empty.

    Attributes:
        lines: The successfully parsed imported lines.
        errors: One entry per rejected row (empty when the whole file is clean).
    """

    model_config = ConfigDict(frozen=True)

    lines: list[ImportedLineInput] = []
    errors: list[RowError] = []

    @property
    def ok(self) -> bool:
        """Whether every row parsed cleanly (no errors)."""
        return not self.errors
