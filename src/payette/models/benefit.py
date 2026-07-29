# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Taxable-benefit domain models.

Employer-provided **taxable benefits** change the *base* of T4 boxes 14, 24, and
26 and are reported by an *Other Information* code rather than a numbered box. This
module models one benefit as entered by the operator and, crucially, the CRA
**treatment** Payette derives from it — whether the amount is included in box 14,
whether it is pensionable (CPP), whether it is insurable (EI), and which
``OtherInformation`` code it maps to.

Every treatment below traces to **T4130**
(*Employers' Guide — Taxable Benefits and Allowances*) and **RC4120** (*Employers'
Guide — Filing the T4 Slip and Summary*). Payette *collects* the benefit's dollar
value (the operator computes it via T4130 / Form RC18 / CRA's Automobile Benefits
Online Calculator — Payette does not invent the standby-charge formula, mirroring
how box 52 pension adjustments are collected, not computed) and *owns* only the
treatment/reporting.

Shipped benefit set (the common small-employer cases):

* **Automobile** — *personal use of employer's automobile or motor vehicle*. A
  **non-cash** benefit: CPP **yes**, EI **no** (a taxable non-cash benefit is not
  insurable, T4130), income tax **yes**, box 14 **yes**, box 26 **yes**. Reported
  under **Other Information code 34** (RC4120). *"Also report this amount in box
  14."*
* **Housing / board & lodging** — free or subsidized housing, or board and
  lodging. A **non-cash** benefit: CPP **yes**, income tax **yes**, box 14
  **yes**. EI is **conditional** — a non-cash benefit is insurable **only if the
  employee also receives cash earnings in the same pay period**; if no cash is
  paid that period it is not insurable (T4130 benefits-chart footnote 9). Reported
  under **Other Information code 30** (RC4120). *"Also report this amount in box
  14."*

Further benefit families (group-term life, low-interest loans, cash allowances →
code 40, special-work-site exclusions → code 31, etc.) are incremental follow-ups
and are deliberately **not** offered here (no silent defaults — only the types
above are selectable).

All monetary fields are :class:`~decimal.Decimal`. The models are frozen.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator

from payette.models.validators import parse_money


class BenefitType(StrEnum):
    """The taxable-benefit types Payette computes treatment for.

    The string values are the ``pay_benefit.benefit_type`` CHECK-constrained codes.
    """

    AUTOMOBILE = "automobile"
    HOUSING_BOARD_LODGING = "housing_board_lodging"


# The ``pay_benefit.benefit_type`` CHECK values, mirrored for the migration.
BENEFIT_TYPE_VALUES: tuple[str, ...] = tuple(t.value for t in BenefitType)


@dataclass(frozen=True)
class BenefitSpec:
    """The fixed CRA treatment of one benefit type (T4130 / RC4120 — never invented).

    Attributes:
        oi_code: The ``OtherInformation`` code the benefit reports under (RC4120).
        label: Operator-facing label (matches the RC4120 code meaning).
        in_box14: Whether the benefit's value is also included in box 14
            (employment income). True for every code Payette ships here (30, 34).
        pensionable: Whether the benefit is pensionable — CPP is deducted and the
            value is reported in box 26 (T4130: a taxable non-cash benefit is
            pensionable). True for both shipped types.
        ei_when_cash_only: EI treatment. ``False`` → never insurable (the
            automobile benefit; T4130: a taxable non-cash benefit is not
            insurable). ``True`` → insurable **only if** cash earnings are also
            paid in the pay period (housing/board & lodging; T4130 footnote 9).
    """

    oi_code: int
    label: str
    in_box14: bool
    pensionable: bool
    ei_when_cash_only: bool


# Per-type treatment, each field cited to T4130 / RC4120 (see module docstring).
BENEFIT_SPECS: dict[BenefitType, BenefitSpec] = {
    BenefitType.AUTOMOBILE: BenefitSpec(
        oi_code=34,
        label="Personal use of employer's automobile or motor vehicle",
        in_box14=True,
        pensionable=True,
        # Non-cash automobile benefit: EI is a hard "no" (T4130 benefits chart).
        ei_when_cash_only=False,
    ),
    BenefitType.HOUSING_BOARD_LODGING: BenefitSpec(
        oi_code=30,
        label="Housing, board and lodging",
        in_box14=True,
        pensionable=True,
        # Non-cash housing/board & lodging: insurable only if cash earnings are
        # also paid in the pay period (T4130 benefits-chart footnote 9).
        ei_when_cash_only=True,
    ),
}


def benefit_is_insurable(benefit_type: BenefitType, *, cash_earnings: Decimal) -> bool:
    """Return whether a benefit is EI-insurable given the period's cash earnings.

    Applies the T4130 non-cash rule: the automobile benefit is never insurable; the
    housing/board & lodging benefit is insurable only when the employee is also paid
    cash earnings in the same pay period (footnote 9).

    Args:
        benefit_type: The benefit type.
        cash_earnings: The employee's cash remuneration in the pay period (gross +
            bonus) — the deciding factor for the conditional (housing) case.

    Returns:
        ``True`` if the benefit's value is insurable this period.
    """
    spec = BENEFIT_SPECS[benefit_type]
    if not spec.ei_when_cash_only:
        return False
    return cash_earnings > 0


class BenefitInput(BaseModel):
    """One operator-entered taxable benefit for a native pay-run line.

    Carried on :class:`~payette.models.payrun.LineInput` (like hours/bonus) and
    folded into the deduction request at line build. The amount is the benefit's
    taxable value the operator computed per T4130 (Payette collects it).

    Attributes:
        benefit_type: Which taxable benefit this is (decision-#C set only).
        amount: The benefit's taxable value for the period (``Decimal`` ≥ 0).
    """

    model_config = ConfigDict(frozen=True)

    benefit_type: BenefitType
    amount: Decimal

    @field_validator("amount")
    @classmethod
    def _amount_non_negative(cls, value: Decimal) -> Decimal:
        """Reject a negative benefit amount (a benefit is added income, never < 0)."""
        parsed = parse_money(value)
        if parsed < 0:
            raise ValueError("Benefit amount must not be negative")
        return parsed


class PayBenefit(BaseModel):
    """One persisted taxable benefit on a pay line (one ``pay_benefit`` row).

    Records the operator's benefit *input* (type, amount) together with the CRA
    treatment **resolved at line build** — the ``OtherInformation`` code, box-14
    inclusion, and the pensionable/insurable determinations. Storing the resolved
    determinations pins the (period-dependent) EI insurability so a later year-end
    read reproduces the filed figures exactly. The model is frozen; ``id`` is
    ``None`` before insertion.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        pay_line_id: The pay line this benefit belongs to (cascades on recompute).
        benefit_type: The taxable-benefit type.
        amount: The benefit's taxable value for the period.
        oi_code: The ``OtherInformation`` code (RC4120) — 30 or 34.
        in_box14: Whether the amount is included in box 14 (True for 30/34).
        pensionable: Whether the amount is pensionable (added to the box-26 base).
        insurable: Whether the amount is insurable (added to the box-24 base) —
            resolved for the period (T4130 footnote 9 for the housing case).
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    pay_line_id: int
    benefit_type: BenefitType
    amount: Decimal = Decimal("0")
    oi_code: int
    in_box14: bool = True
    pensionable: bool = True
    insurable: bool = False

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> PayBenefit:
        """Build a :class:`PayBenefit` from a ``pay_benefit`` result row.

        The stored ``in_box14`` / ``pensionable`` / ``insurable`` are SQLite
        integers (0/1); Pydantic coerces them to ``bool``.
        """
        return cls(**dict(row))

    @classmethod
    def resolve(
        cls,
        benefit_type: BenefitType,
        amount: Decimal,
        *,
        pay_line_id: int,
        cash_earnings: Decimal,
    ) -> PayBenefit:
        """Resolve one benefit's CRA treatment for a period and build the row.

        Derives the ``OtherInformation`` code, box-14 inclusion, and the
        pensionable/insurable determinations from :data:`BENEFIT_SPECS` and the
        period's cash earnings (nothing invented). The EI determination
        is period-dependent for the housing case (T4130 footnote 9).

        Args:
            benefit_type: The taxable-benefit type.
            amount: The benefit's taxable value for the period.
            pay_line_id: The pay line the benefit attaches to.
            cash_earnings: The line's cash remuneration (gross + bonus).

        Returns:
            The resolved :class:`PayBenefit` (unsaved; ``id`` is ``None``).
        """
        spec = BENEFIT_SPECS[benefit_type]
        return cls(
            pay_line_id=pay_line_id,
            benefit_type=benefit_type,
            amount=parse_money(amount),
            oi_code=spec.oi_code,
            in_box14=spec.in_box14,
            pensionable=spec.pensionable,
            insurable=benefit_is_insurable(benefit_type, cash_earnings=cash_earnings),
        )


# The ``pay_benefit`` money/flag columns written to / read from the table, in a
# fixed order (excludes ``id``); matches :class:`PayBenefit` for the insert.
PAY_BENEFIT_FIELDS: tuple[str, ...] = (
    "pay_line_id",
    "benefit_type",
    "amount",
    "oi_code",
    "in_box14",
    "pensionable",
    "insurable",
)
