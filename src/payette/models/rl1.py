# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""RL-1 (Relevé 1) slip and RL-1 Sommaire domain models.

Typed representations of Quebec's **RL-1 slip** — the provincial wage slip filed
with **Revenu Québec** *in addition to* the CRA T4 for every Quebec employee —
and the **RL-1 Sommaire** (RLZ-1.S) totalling a year's RL-1 slips.

Box list and rules are confirmed against Revenu Québec's guide **RL-1.G-V**
(*Guide to Filing the RL-1 Slip — Employment and Other Income*) and the summary
guide **RLZ-1.S.G-V**; box letters are cited inline as ``RL-1.G`` / ``RLZ-1.S.G``.
No box is invented: every RL-1 box is assembled from the SAME stored
Quebec pay-line / T4 figures that back the CRA T4, never recomputed.

The boxes Payette populates on a standard employer's RL-1 (all traceable to
stored data):

* **A** Employment income ← T4 box 14 (employment income).
* **B.A** QPP base + first additional contribution ← T4 box 17 (employee QPP).
* **B.B** Second additional QPP (QPP2) contribution ← T4 box 17A (employee QPP2).
* **C** EI premium ← T4 box 18 (employee EI).
* **D** RPP contribution ← T4 box 20 (RPP).
* **E** Québec income tax withheld ← the QC employee's **provincial** income tax
  (the Quebec tax; *not* the federal tax reported on T4 box 22 — see the
  box-22 fix in :mod:`payette.services.yearend`).
* **F** Union dues ← T4 box 44 (union dues).
* **G** Pensionable salary/wages under the QPP ← T4 box 26 (CPP/QPP pensionable;
  shared). ``0`` when none (RL-1.G: box G is always completed).
* **H** QPIP premium ← T4 box 55 (QPIP premiums).
* **I** Eligible salary/wages under the QPIP ← T4 box 56 (QPIP insurable). ``0``
  when none (RL-1.G: box I is always completed).
* **N** Charitable donations ← T4 box 46 (charitable donations).
* **V** Meals and lodging (taxable benefit) ← the ``housing_board_lodging``
  taxable-benefit total, if any.
* **W** Motor vehicle (taxable benefit) ← the ``automobile`` taxable-benefit
  total, if any.

Boxes **J, K, L, M, O, P, Q, R, S, T** and the case-O RL codes are left absent
(zero) on a standard payroll and are **not** computed here (RL-1.G). They are not
modelled as fields: adding them would imply a source Payette does not have.
Should a future session populate them, add the field + its stored source then.

The **slip type** ("Code du relevé") is ``R`` original / ``A`` amended / ``D``
cancelled (RL-1.G). It is mapped from the T4 slip's ``report_type_code``
(``O``→``R``, ``A``→``A``, ``C``→``D``) at assembly.

The employee's **SIN** is sensitive PII the RL-1 legitimately carries —
it belongs on the slip and nowhere else; it is validated to nine digits at
construction and its validation errors never echo the value. All monetary fields
are :class:`~decimal.Decimal`. The models are frozen.
"""

from __future__ import annotations

import re
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator

# RL-1 slip type ("Code du relevé", RL-1.G): R original / A amended / D cancelled.
RL1_SLIP_TYPES: frozenset[str] = frozenset({"R", "A", "D"})

# Map a T4 report-type code (RC4120: O/A/C) to the RL-1 slip type (RL-1.G: R/A/D).
RL1_SLIP_TYPE_BY_T4: dict[str, str] = {"O": "R", "A": "A", "C": "D"}

_SIN_RE = re.compile(r"^\d{9}$")


class RL1Slip(BaseModel):
    """One Quebec employee's RL-1 slip for one tax year (RL-1.G). Frozen.

    Carries the employee identity (name, SIN, address) alongside the RL-1 boxes.
    Amounts are non-negative :class:`~decimal.Decimal`; the SIN is validated to
    nine digits at construction (value-free errors). This is the value
    object the RL-1 assembly (:mod:`payette.output.rl1`) builds from the stored
    Quebec T4 slip and pay-line data and the serializer
    (:mod:`payette.output.rl1_xml`) emits.

    Attributes:
        slip_type_code: RL-1 slip type — ``"R"`` original, ``"A"`` amended,
            ``"D"`` cancelled (RL-1.G "Code du relevé").
        last_name: Employee surname (required).
        first_name: Employee given name, or ``None``.
        sin: Employee SIN, nine digits — sensitive PII.
        address_line1/2, city, province_code, postal_code, country_code: Address
            parts; any may be ``None`` to omit.
        box_a_employment_income: Box A — employment income (RL-1.G).
        box_ba_qpp_contribution: Box B.A — QPP base + first additional (RL-1.G).
        box_bb_qpp2_contribution: Box B.B — second additional QPP / QPP2 (RL-1.G).
        box_c_ei_premium: Box C — employee EI premium (RL-1.G).
        box_d_rpp_contribution: Box D — RPP contribution (RL-1.G).
        box_e_quebec_income_tax: Box E — Québec income tax withheld (RL-1.G).
        box_f_union_dues: Box F — union dues (RL-1.G).
        box_g_qpp_pensionable_salary: Box G — pensionable salary/wages under the
            QPP; always completed, ``0`` when none (RL-1.G).
        box_h_qpip_premium: Box H — QPIP premium (RL-1.G).
        box_i_qpip_eligible_salary: Box I — eligible salary/wages under the QPIP;
            always completed, ``0`` when none (RL-1.G).
        box_n_charitable_donations: Box N — charitable donations (RL-1.G).
        box_v_meals_lodging: Box V — meals and lodging taxable benefit (RL-1.G).
        box_w_motor_vehicle: Box W — motor-vehicle taxable benefit (RL-1.G).
    """

    model_config = ConfigDict(frozen=True)

    slip_type_code: str = "R"

    last_name: str
    first_name: str | None = None
    sin: str
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province_code: str | None = None
    postal_code: str | None = None
    country_code: str | None = None

    box_a_employment_income: Decimal = Decimal("0")
    box_ba_qpp_contribution: Decimal = Decimal("0")
    box_bb_qpp2_contribution: Decimal = Decimal("0")
    box_c_ei_premium: Decimal = Decimal("0")
    box_d_rpp_contribution: Decimal = Decimal("0")
    box_e_quebec_income_tax: Decimal = Decimal("0")
    box_f_union_dues: Decimal = Decimal("0")
    box_g_qpp_pensionable_salary: Decimal = Decimal("0")
    box_h_qpip_premium: Decimal = Decimal("0")
    box_i_qpip_eligible_salary: Decimal = Decimal("0")
    box_n_charitable_donations: Decimal = Decimal("0")
    box_v_meals_lodging: Decimal = Decimal("0")
    box_w_motor_vehicle: Decimal = Decimal("0")

    @field_validator("slip_type_code")
    @classmethod
    def _slip_type_valid(cls, value: str) -> str:
        if value not in RL1_SLIP_TYPES:
            raise ValueError(
                "RL-1 slip type must be 'R' (original), 'A' (amended), or 'D' (cancelled)"
            )
        return value

    @field_validator("sin")
    @classmethod
    def _sin_valid(cls, value: str) -> str:
        # Message is value-free: reports only the shape, never the SIN.
        if not _SIN_RE.match(value):
            raise ValueError("SIN must be 9 numeric digits")
        return value

    @field_validator(
        "box_a_employment_income",
        "box_ba_qpp_contribution",
        "box_bb_qpp2_contribution",
        "box_c_ei_premium",
        "box_d_rpp_contribution",
        "box_e_quebec_income_tax",
        "box_f_union_dues",
        "box_g_qpp_pensionable_salary",
        "box_h_qpip_premium",
        "box_i_qpip_eligible_salary",
        "box_n_charitable_donations",
        "box_v_meals_lodging",
        "box_w_motor_vehicle",
    )
    @classmethod
    def _amount_non_negative(cls, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError("an RL-1 amount must not be negative")
        return value


class RL1Summary(BaseModel):
    """The RL-1 Sommaire (RLZ-1.S) for one tax year (RLZ-1.S.G). Frozen.

    Totals a year's RL-1 slips plus the matching employer contributions. QPP and
    QPP2 are employer-matched (the employer contribution equals the employee's),
    so the employer QPP/QPP2 totals mirror the summed employee amounts; the
    employer QPIP is summed independently from the Quebec pay lines. All money is
    non-negative :class:`~decimal.Decimal`.

    The employer contributions to the **health services fund (FSS)**, the
    **labour-standards contribution**, and the **WSDRF** depend on
    payroll-total / sector rules and are **deferred** (Quebec
    remittances) — they are held here at ``0`` and not computed.

    Attributes:
        tax_year: The calendar tax year.
        slip_count: Number of RL-1 slips in the summary.
        total_quebec_income_tax: Σ box E — total Québec income tax withheld
            (RLZ-1.S.G).
        qpp_employee: Σ box B.A — total employee QPP (base + first additional).
        qpp_employer: Total employer QPP — equal to :attr:`qpp_employee` (matched).
        qpp2_employee: Σ box B.B — total employee second additional QPP (QPP2).
        qpp2_employer: Total employer QPP2 — equal to :attr:`qpp2_employee`.
        qpip_employee: Σ box H — total employee QPIP premium.
        qpip_employer: Total employer QPIP premium (Σ the Quebec pay lines'
            employer QPIP).
        health_services_fund: Employer FSS contribution — **deferred**,
            held at ``0`` here (RLZ-1.S.G).
        labour_standards_contribution: Employer labour-standards contribution —
            **deferred**, held at ``0`` here (RLZ-1.S.G).
        wsdrf_contribution: Workforce Skills Development and Recognition Fund
            contribution — **deferred**, held at ``0`` here (RLZ-1.S.G).
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    slip_count: int = 0

    total_quebec_income_tax: Decimal = Decimal("0")
    qpp_employee: Decimal = Decimal("0")
    qpp_employer: Decimal = Decimal("0")
    qpp2_employee: Decimal = Decimal("0")
    qpp2_employer: Decimal = Decimal("0")
    qpip_employee: Decimal = Decimal("0")
    qpip_employer: Decimal = Decimal("0")

    # Employer contributions deferred (Quebec remittances). Held
    # at 0 and never computed here — FSS/labour-standards/WSDRF depend on
    # payroll-total and sector rules Payette does not yet model.
    health_services_fund: Decimal = Decimal("0")
    labour_standards_contribution: Decimal = Decimal("0")
    wsdrf_contribution: Decimal = Decimal("0")
