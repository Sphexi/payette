# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Combinatorial case generation for the engine-matrix harness.

The base grid is province x pay-period x income x claim-code; the incomes are
chosen so that, once annualised, they cross the statutory thresholds (EI maximum
insurable earnings, the CPP YMPE, the CPP2 YAMPE, and the federal BPAF-clawback
band). Targeted cases then exercise the paths a plain grid misses — YTD cap
clamping, CPP2 activation, withholdings, bonuses, partial-year CPP, the Ontario
tax-reduction dependants, and the Quebec-only inputs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from payette.engine.interface import (
    SUPPORTED_PAY_PERIODS,
    SUPPORTED_PROVINCES,
    DeductionRequest,
)

_CENT = Decimal("0.01")

# Annual income targets that cross the statutory thresholds when annualised.
_ANNUAL_TARGETS_BASE = (
    "6000",
    "15000",
    "30000",
    "45000",
    "65700",
    "74600",
    "85000",
    "100000",
    "150000",
    "181440",
    "220000",
    "260000",
    "400000",
)
# Extra points for --scale full (finer granularity around the caps and brackets).
_ANNUAL_TARGETS_EXTRA = (
    "10000",
    "25000",
    "40000",
    "55000",
    "70000",
    "80000",
    "120000",
    "200000",
    "300000",
)

# federal / provincial claim-code pairs (0 = no credit, 1 = basic, 10 = top code).
# The provincial code is ignored for Quebec.
_CLAIM_COMBOS = ((1, 1), (0, 0), (3, 2), (10, 10))


@dataclass(frozen=True)
class CaseCaps:
    """Edition caps the targeted (YTD/cap) cases need to build realistic inputs."""

    ympe: Decimal
    cpp_max_total: Decimal
    cpp_max_base: Decimal
    ei_max_premium: Decimal


def _gross_for(annual: Decimal, pay_period: int) -> Decimal:
    """Per-period gross for an annual target at a given pay-period frequency."""
    return (annual / pay_period).quantize(_CENT)


def _base_grid(targets: tuple[str, ...]) -> list[DeductionRequest]:
    """Province x pay-period x income x claim-code grid (the bulk of the matrix)."""
    reqs: list[DeductionRequest] = []
    for province in SUPPORTED_PROVINCES:
        for pay_period in SUPPORTED_PAY_PERIODS:
            for target in targets:
                gross = _gross_for(Decimal(target), pay_period)
                for fcc, pcc in _CLAIM_COMBOS:
                    reqs.append(
                        DeductionRequest(
                            province=province,
                            pay_period=pay_period,
                            gross_pay=gross,
                            federal_claim_code=fcc,
                            provincial_claim_code=pcc,
                        )
                    )
    return reqs


def _targeted(caps: CaseCaps) -> list[DeductionRequest]:
    """Focused cases exercising YTD caps, CPP2 activation, withholdings, bonuses, etc."""
    reqs: list[DeductionRequest] = []
    for province in SUPPORTED_PROVINCES:
        reqs.extend(
            (
                # YTD fully capped: CPP and EI already at the annual max.
                DeductionRequest(
                    province=province,
                    pay_period=26,
                    gross_pay=Decimal("2500"),
                    ytd_cpp=caps.cpp_max_total,
                    ytd_ei=caps.ei_max_premium,
                ),
                # YTD just below the CPP cap: a partial, clamped contribution.
                DeductionRequest(
                    province=province,
                    pay_period=26,
                    gross_pay=Decimal("2500"),
                    ytd_cpp=caps.cpp_max_total - Decimal("50"),
                ),
                # CPP2 activation: pensionable YTD above the YMPE, base CPP maxed.
                DeductionRequest(
                    province=province,
                    pay_period=12,
                    gross_pay=Decimal("6000"),
                    ytd_pensionable=caps.ympe + Decimal("5000"),
                    ytd_cpp=caps.cpp_max_base,
                ),
                # Withholdings that reduce tax at source (F / U1 / L).
                DeductionRequest(
                    province=province,
                    pay_period=26,
                    gross_pay=Decimal("3000"),
                    rpp_contributions=Decimal("150"),
                    union_dues=Decimal("40"),
                    additional_tax=Decimal("25"),
                ),
                # Partial-year CPP (turned 18 / CPT30 mid-year).
                DeductionRequest(
                    province=province,
                    pay_period=12,
                    gross_pay=Decimal("5000"),
                    cpp_months=6,
                ),
            )
        )
        if province != "QC":
            # A bonus period (T4127 bonus method). Quebec bonus/retroactive source
            # deductions are not yet implemented, so QC is excluded here.
            reqs.append(
                DeductionRequest(
                    province=province,
                    pay_period=26,
                    gross_pay=Decimal("2500"),
                    bonus=Decimal("5000"),
                )
            )
    # Ontario tax-reduction dependants (factor Y) — Ontario only.
    for kids, infirm in ((1, 0), (2, 1), (0, 2)):
        reqs.append(
            DeductionRequest(
                province="ON",
                pay_period=26,
                gross_pay=Decimal("1800"),
                on_dependants_children=kids,
                on_dependants_disabled=infirm,
            )
        )
    # Quebec-only inputs: the TP-1015.3-V personal amount and FTQ/Fondaction shares.
    reqs.extend(
        (
            DeductionRequest(
                province="QC",
                pay_period=26,
                gross_pay=Decimal("2500"),
                quebec_personal_amount=Decimal("18000"),
            ),
            DeductionRequest(
                province="QC",
                pay_period=26,
                gross_pay=Decimal("3000"),
                quebec_ftq_shares=Decimal("200"),
                quebec_fondaction_shares=Decimal("100"),
            ),
        )
    )
    return reqs


def generate_cases(caps: CaseCaps, *, scale: str = "base") -> list[DeductionRequest]:
    """Build the full case matrix.

    ``scale='base'`` is the province x period x 13-income x 4-claim grid plus the
    targeted cases (~2,700). ``scale='full'`` adds finer income granularity
    (~4,600+). Every element is a valid :class:`DeductionRequest`.
    """
    targets = _ANNUAL_TARGETS_BASE
    if scale == "full":
        targets = tuple(sorted(set(_ANNUAL_TARGETS_BASE + _ANNUAL_TARGETS_EXTRA), key=Decimal))
    return _base_grid(targets) + _targeted(caps)
