# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Employer-side statutory contributions.

The employer owes its own CPP, CPP2, and EI on top of the amounts withheld from
the employee. Those employer amounts are **not** part of the employee deduction
path (the :class:`~payette.engine.interface.DeductionResponse` carries only what
is withheld *from* the employee); they are derived here and used by the
remittance path. Deriving them lives inside ``engine/`` so the
one authoritative statement of the rule sits next to the calculation boundary.

The rule (CRA employer contribution guide):

* **Employer CPP = employee CPP** — the employer matches the employee's total
  base-plus-first-additional CPP contribution one-for-one. For a Quebec employee
  the same rule matches the employee **QPP** (Revenu Québec TP-1015.F-V §3.2).
* **Employer CPP2 = employee CPP2** — the employer matches the second additional
  CPP/QPP contribution one-for-one.
* **Employer EI = employee EI x 1.4** — the employer's EI premium is 1.4 times
  the amount withheld from the employee (the 1.4x rule applies in Quebec too, at
  the reduced Quebec EI rate).
* **Employer QPIP** (Quebec only) — the employer premium is **not** 1.4x the
  employee's; it is the QPIP *employer* rate applied to the same insurable
  earnings. Because both the employee and employer QPIP maximums are the same
  insurable-earnings ceiling times their respective rates, the employer premium is
  the employee premium scaled by ``employer_rate / employee_rate`` (Revenu Québec
  TP-1015.F-V §4.2). It is passed in by the caller, which sources the two QPIP
  rates from the edition data through the boundary
  (:func:`payette.engine.interface.quebec_employer_qpip`); ``0`` for non-Quebec.

All amounts are :class:`~decimal.Decimal`. The two matched CPP figures
come straight from the (already CRA-rounded) employee amounts, so they are exact;
the EI multiple is rounded to the nearest cent (round half up) here for per-line
storage. Payette's authoritative remittance total is computed over
the stored line amounts.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, ConfigDict

from payette.engine.interface import DeductionResponse

_CENT = Decimal("0.01")


def _round_cent(value: Decimal) -> Decimal:
    """Round a monetary amount to the nearest cent (CRA rule, round half up)."""
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


class EmployerContribution(BaseModel):
    """The employer-side statutory contributions for one pay line.

    Mirrors the employer columns on ``pay_line`` (``employer_cpp``,
    ``employer_cpp2``, ``employer_ei``). All values are
    :class:`~decimal.Decimal`. The model is frozen.

    Attributes:
        employer_cpp: Employer CPP/QPP contribution (equal to the employee's).
        employer_cpp2: Employer CPP2/QPP2 contribution (equal to the employee's).
        employer_ei: Employer EI premium (employee EI x 1.4, rounded to a cent).
        employer_qpip: Employer QPIP premium (Quebec only; ``0`` elsewhere).
        total: Sum of the employer amounts (audit convenience).
    """

    model_config = ConfigDict(frozen=True)

    employer_cpp: Decimal
    employer_cpp2: Decimal
    employer_ei: Decimal
    employer_qpip: Decimal = Decimal("0")
    total: Decimal


def employer_contribution(
    response: DeductionResponse,
    *,
    ei_multiplier: Decimal,
    employer_qpip: Decimal = Decimal("0"),
) -> EmployerContribution:
    """Derive the employer-side contributions for one employee deduction result.

    Applies the rule: employer CPP/CPP2 (or QPP/QPP2 in Quebec) equal the
    employee amounts and employer EI is the employee EI premium times
    ``ei_multiplier`` (1.4 for 2026), rounded to the nearest cent. The multiplier is
    edition-sourced from the config residue and supplied by the caller through the
    boundary (:func:`payette.engine.interface.employer_ei_multiplier`) so this
    remittance-path helper never reads the config directly. For
    a Quebec employee the caller also supplies the employer QPIP premium (which
    follows a different rate, not the 1.4x EI rule — see the module docstring); it is
    added to the total. ``employer_qpip`` defaults to ``0`` for the non-Quebec path.

    Args:
        response: The employee's per-period :class:`DeductionResponse` from the
            calculation boundary.
        ei_multiplier: The employer EI premium multiplier for the edition (from
            :func:`payette.engine.interface.employer_ei_multiplier`).
        employer_qpip: The employer QPIP premium for a Quebec employee, already
            rounded to a cent (from
            :func:`payette.engine.interface.quebec_employer_qpip`); ``0`` elsewhere.

    Returns:
        The matching :class:`EmployerContribution`.
    """
    employer_cpp = response.cpp_total
    employer_cpp2 = response.cpp2
    employer_ei = _round_cent(response.ei_premium * ei_multiplier)
    total = employer_cpp + employer_cpp2 + employer_ei + employer_qpip
    return EmployerContribution(
        employer_cpp=employer_cpp,
        employer_cpp2=employer_cpp2,
        employer_ei=employer_ei,
        employer_qpip=employer_qpip,
        total=total,
    )
