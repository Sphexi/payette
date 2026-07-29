# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Pay-run and pay-line domain models.

Typed, validated representations of the ``pay_run`` and ``pay_line`` tables, plus
the small :class:`LineInput` value object carrying the per-employee run-time
inputs the operator supplies for a native pay run (hours worked for hourly
employees, and any bonus this period).

Two kinds of pay entry share these tables: ``native``
runs are engine-computed and produce paystubs/payments; ``imported`` runs are
transcribed historical figures. The models cover both origins so imports reuse
them unchanged.

All monetary fields are :class:`~decimal.Decimal`; the ``money`` columns
are stored as canonical decimal TEXT and coerced back on read.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from payette.engine.interface import SUPPORTED_PAY_PERIODS, SUPPORTED_PROVINCES
from payette.models.benefit import BenefitInput
from payette.models.validators import parse_money

# Enum-like values matching the schema CHECK constraints.
PAY_RUN_ORIGINS: tuple[str, ...] = ("native", "imported")
PAY_RUN_STATUSES: tuple[str, ...] = ("draft", "finalized")


class LineInput(BaseModel):
    """Per-employee operator inputs for one native pay-run line.

    Salaried employees need no input — their gross is their per-period pay rate.
    Hourly employees require :attr:`hours` so the run can compute
    ``gross = pay_rate x hours``. A ``bonus`` may be supplied for either type.

    The model is frozen. Monetary/quantity values are :class:`~decimal.Decimal`.

    Attributes:
        employee_id: The employee this input applies to.
        hours: Hours worked this period (hourly employees only); ``None`` for
            salaried. Must be non-negative when present.
        bonus: Non-periodic (bonus/retroactive) payment this period; defaults to
            zero.
        benefits: Taxable benefits provided this period (auto, housing/board &
            lodging); folded into the deduction request and reported
            via box 14 + an Other Information code. Empty by default.
    """

    model_config = ConfigDict(frozen=True)

    employee_id: int
    hours: Decimal | None = None
    bonus: Decimal = Decimal("0")
    benefits: list[BenefitInput] = []

    @field_validator("hours")
    @classmethod
    def _hours_non_negative(cls, value: Decimal | None) -> Decimal | None:
        """Reject negative hours; ``None`` (salaried) passes through."""
        if value is None:
            return None
        parsed = parse_money(value)
        if parsed < 0:
            raise ValueError("Hours must not be negative")
        return parsed

    @field_validator("bonus")
    @classmethod
    def _bonus_non_negative(cls, value: Decimal) -> Decimal:
        """Reject a negative bonus."""
        parsed = parse_money(value)
        if parsed < 0:
            raise ValueError("Bonus must not be negative")
        return parsed


class PayRun(BaseModel):
    """A single pay run (one ``pay_run`` row).

    A native run pins the CRA :attr:`edition_id` in effect on its pay date and
    carries no import batch; an imported run pins no edition and references its
    :attr:`import_batch_id` (schema CHECK enforces the pairing). The model is
    frozen; ``id`` is ``None`` before the row is inserted.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        pay_date: The date wages are paid; resolves the CRA edition and tax year.
        period_start: First day of the pay period covered.
        period_end: Last day of the pay period covered.
        pay_period: Pay-period frequency (periods/year); one of
            :data:`~payette.engine.interface.SUPPORTED_PAY_PERIODS`.
        edition_id: The pinned CRA edition id (native runs); ``None`` for imports.
        origin: ``"native"`` or ``"imported"``.
        import_batch_id: The provenance batch (imported runs); ``None`` for native.
        status: ``"draft"`` or ``"finalized"``.
        created_at: Creation timestamp (UTC ISO-8601).
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    pay_date: date
    period_start: date
    period_end: date
    pay_period: int
    edition_id: int | None = None
    origin: str
    import_batch_id: int | None = None
    status: str = "draft"
    created_at: datetime

    @field_validator("pay_period")
    @classmethod
    def _pay_period_supported(cls, value: int) -> int:
        """Reject a pay-period frequency outside the four CRA standard ones."""
        if value not in SUPPORTED_PAY_PERIODS:
            raise ValueError(
                f"Unsupported pay period {value!r}; supported: "
                f"{', '.join(str(p) for p in SUPPORTED_PAY_PERIODS)}"
            )
        return value

    @field_validator("origin")
    @classmethod
    def _origin_valid(cls, value: str) -> str:
        """Reject an origin outside ``native``/``imported``."""
        if value not in PAY_RUN_ORIGINS:
            raise ValueError(f"origin must be one of {', '.join(PAY_RUN_ORIGINS)}")
        return value

    @field_validator("status")
    @classmethod
    def _status_valid(cls, value: str) -> str:
        """Reject a status outside ``draft``/``finalized``."""
        if value not in PAY_RUN_STATUSES:
            raise ValueError(f"status must be one of {', '.join(PAY_RUN_STATUSES)}")
        return value

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> PayRun:
        """Build a :class:`PayRun` from a ``pay_run`` result row."""
        return cls(**dict(row))


class PayLine(BaseModel):
    """A single employee's line within a pay run (one ``pay_line`` row).

    Mirrors the ``pay_line`` table. For a native line the deduction figures are
    engine-computed; for an imported line they are transcribed as entered. The
    model is frozen; ``id`` is ``None`` before insertion.

    Income-tax storage convention (native lines): the calculation boundary
    returns ``federal_tax``/``provincial_tax`` as the periodic T1/P and T2/P
    amounts, while the additional-tax ``L`` appears only in the total and the
    bonus tax is a separate combined figure. So the persisted split stores
    ``provincial_tax`` verbatim and folds ``L``, the bonus tax, and the ±cent
    periodic-rounding reconciliation into ``federal_tax`` — guaranteeing
    ``federal_tax + provincial_tax`` equals the exact total income tax withheld
    (what remittances and T4 Box 22 need). The fed/prov split is therefore
    approximate only in periods with additional tax or a bonus.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        pay_run_id: The owning pay run.
        employee_id: The employee this line is for.
        origin: ``"native"`` or ``"imported"``.
        gross: Base gross remuneration for the period (excludes ``bonus``).
        bonus: Non-periodic (bonus/retroactive) payment this period.
        federal_tax: Federal income tax withheld (see storage convention above).
        provincial_tax: Provincial income tax withheld.
        cpp: Employee CPP contribution (base + first additional).
        cpp2: Employee second additional CPP (CPP2) contribution.
        ei: Employee EI premium.
        rpp: Registered contribution withheld reducing tax at source (factor
            ``F`` — RPP and/or group RRSP). Only the RPP part is T4 box 20.
        group_rrsp: Portion of :attr:`rpp` that is a group RRSP, excluded from T4
            box 20 (RC4120); ``≤ rpp``.
        union_dues: Union dues withheld.
        charitable_donations: Payroll-deducted charitable donations (T4 box 46).
        other_deductions: Any other deductions withheld.
        net: Net pay = gross + bonus - all withholdings.
        cpp_pensionable_earnings: CPP/QPP pensionable base for this line (T4 box
            26), or ``None`` to mean "same as gross + bonus". A reduced value
            records RC4120's exclusion of non-pensionable-period pay (before/at the
            month turned 18, after the month turned 70, disability, CPT30).
        ei_insurable_earnings: EI insurable base for this line (T4 box 24), or
            ``None`` to mean "same as gross + bonus".
        qpip: Employee QPIP (Quebec Parental Insurance Plan) premium for a QC line
            (T4 box 55); ``0`` for a non-Quebec line (QPIP is Quebec-only).
        employer_qpip: Employer QPIP premium for a QC line, computed in the
            remittance path; ``0`` for a non-Quebec line.
        qpip_insurable_earnings: QPIP insurable base for this line (T4 box 56), or
            ``None`` to mean "same as gross + bonus", mirroring
            :attr:`ei_insurable_earnings`.
        employer_cpp: Employer CPP contribution.
        employer_cpp2: Employer CPP2 contribution.
        employer_ei: Employer EI premium.
        td1_federal_claim_code: Federal claim code used for this line (snapshot).
        td1_provincial_claim_code: Provincial claim code used (snapshot).
        province_of_employment: Province of employment used (snapshot).
        insurable_hours: Hours worked this period, retained perpetually from the
            run input (hourly lines) for re-calc / proof-of-math and ROE block
            15A. ``None`` for salaried lines and any line written before the
            hours-retention migration.
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    pay_run_id: int
    employee_id: int
    origin: str

    gross: Decimal
    bonus: Decimal = Decimal("0")
    federal_tax: Decimal
    provincial_tax: Decimal
    cpp: Decimal
    cpp2: Decimal
    ei: Decimal
    rpp: Decimal = Decimal("0")
    group_rrsp: Decimal = Decimal("0")
    union_dues: Decimal = Decimal("0")
    charitable_donations: Decimal = Decimal("0")
    other_deductions: Decimal = Decimal("0")
    net: Decimal

    employer_cpp: Decimal = Decimal("0")
    employer_cpp2: Decimal = Decimal("0")
    employer_ei: Decimal = Decimal("0")

    td1_federal_claim_code: int = Field(ge=0, le=10)
    td1_provincial_claim_code: int = Field(ge=0, le=10)
    province_of_employment: str

    insurable_hours: Decimal | None = None
    cpp_pensionable_earnings: Decimal | None = None
    ei_insurable_earnings: Decimal | None = None

    # Quebec Parental Insurance Plan. ``qpip``/``employer_qpip`` are
    # 0 for a non-Quebec line; ``qpip_insurable_earnings`` NULL = "same as gross +
    # bonus" (T4 box 56), like ``ei_insurable_earnings``.
    qpip: Decimal = Decimal("0")
    employer_qpip: Decimal = Decimal("0")
    qpip_insurable_earnings: Decimal | None = None

    @field_validator("insurable_hours")
    @classmethod
    def _insurable_hours_non_negative(cls, value: Decimal | None) -> Decimal | None:
        """Reject negative hours; ``None`` (salaried / not recorded) passes through."""
        if value is not None and value < 0:
            raise ValueError("insurable_hours must not be negative")
        return value

    @field_validator("cpp_pensionable_earnings", "ei_insurable_earnings", "qpip_insurable_earnings")
    @classmethod
    def _base_override_non_negative(cls, value: Decimal | None) -> Decimal | None:
        """Reject a negative pensionable/insurable override; ``None`` passes through."""
        if value is not None and value < 0:
            raise ValueError("pensionable/insurable earnings must not be negative")
        return value

    @model_validator(mode="after")
    def _group_rrsp_within_rpp(self) -> PayLine:
        """The group-RRSP portion is a signed subset of the registered contribution.

        Box 20 is ``rpp - group_rrsp``; the RRSP part must share ``rpp``'s sign and
        not exceed it in magnitude (reversal lines carry both as negatives).
        """
        if self.rpp * self.group_rrsp < 0 or abs(self.group_rrsp) > abs(self.rpp):
            raise ValueError(
                "group_rrsp must be a same-signed portion of rpp (|group_rrsp| <= |rpp|)"
            )
        return self

    @field_validator("origin")
    @classmethod
    def _origin_valid(cls, value: str) -> str:
        """Reject an origin outside ``native``/``imported``."""
        if value not in PAY_RUN_ORIGINS:
            raise ValueError(f"origin must be one of {', '.join(PAY_RUN_ORIGINS)}")
        return value

    @field_validator("province_of_employment")
    @classmethod
    def _province_supported(cls, value: str) -> str:
        """Reject a province of employment the engine does not support."""
        code = value.strip().upper()
        if code not in SUPPORTED_PROVINCES:
            raise ValueError(
                f"Unsupported province {value!r}; supported: {', '.join(SUPPORTED_PROVINCES)}"
            )
        return code

    @property
    def total_income_tax(self) -> Decimal:
        """Total income tax withheld on this line (federal + provincial)."""
        return self.federal_tax + self.provincial_tax

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> PayLine:
        """Build a :class:`PayLine` from a ``pay_line`` result row."""
        return cls(**dict(row))
