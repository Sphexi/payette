# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Property/invariant checks for one per-period deduction result.

These hold for **every** result regardless of province, so they validate the
whole 13-jurisdiction matrix where an independent reference implementation is not
available. A violation is a real bug. The CPP/EI annual-cap ceilings use the
national CPP/EI maximums (identical across the non-Quebec provinces); Quebec runs
on QPP/QPIP/Quebec-EI with different ceilings, so the cap-magnitude checks are
skipped for Quebec — the structural checks (non-negativity, whole cents,
total-of-components) still apply.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from payette.engine.interface import DeductionRequest, DeductionResponse

CENT = Decimal("0.01")
ZERO = Decimal(0)

_AMOUNT_FIELDS = (
    "federal_tax",
    "provincial_tax",
    "total_tax",
    "cpp_total",
    "cpp_base_portion",
    "cpp2",
    "ei_premium",
    "qpip_premium",
    "total_deductions",
)


@dataclass(frozen=True)
class Caps:
    """National CPP/EI annual maximum contributions (same for every non-QC province)."""

    cpp_max_total: Decimal
    cpp2_max: Decimal
    ei_max_premium: Decimal


def _is_cents(value: Decimal) -> bool:
    """True if ``value`` is a whole number of cents (no sub-cent residue)."""
    return value == value.quantize(CENT)


def check_invariants(req: DeductionRequest, resp: DeductionResponse, caps: Caps) -> list[str]:
    """Return a list of invariant-violation messages for one case (empty = all hold)."""
    problems: list[str] = []

    # 1. Non-negativity — no deduction amount can be negative.
    for name in _AMOUNT_FIELDS:
        value = getattr(resp, name)
        if value < ZERO:
            problems.append(f"{name} is negative ({value})")
    if resp.bonus_tax is not None and resp.bonus_tax < ZERO:
        problems.append(f"bonus_tax is negative ({resp.bonus_tax})")

    # 2. Whole cents — a withholding amount is a whole number of cents (T4127 Ch. 1).
    for name in _AMOUNT_FIELDS:
        value = getattr(resp, name)
        if not _is_cents(value):
            problems.append(f"{name} is not a whole number of cents ({value})")
    if resp.bonus_tax is not None and not _is_cents(resp.bonus_tax):
        problems.append(f"bonus_tax is not a whole number of cents ({resp.bonus_tax})")

    # 3. total_deductions is the exact rounded sum of its reported components.
    expected_total = (
        resp.total_tax + resp.cpp_total + resp.cpp2 + resp.ei_premium + resp.qpip_premium
    )
    if resp.bonus_tax is not None:
        expected_total += resp.bonus_tax
    expected_total = expected_total.quantize(CENT)
    if resp.total_deductions != expected_total:
        problems.append(
            f"total_deductions {resp.total_deductions} != sum of components {expected_total}"
        )

    # 6. The base-CPP portion cannot exceed the total CPP contribution.
    if resp.cpp_base_portion > resp.cpp_total + CENT:
        problems.append(
            f"cpp_base_portion {resp.cpp_base_portion} exceeds cpp_total {resp.cpp_total}"
        )

    # Checks that assume the non-QC (T4127) result shape — skipped for Quebec
    # (QPP/QPIP/Quebec-EI ceilings differ, and the QC engine folds bonus tax into
    # total_tax and reports bonus_tax=None). The structural checks above still apply.
    if req.province != "QC":
        # bonus_tax presence tracks the request's bonus (a non-QC concept).
        if req.bonus == ZERO and resp.bonus_tax is not None:
            problems.append(f"bonus_tax is set ({resp.bonus_tax}) but the request has no bonus")
        if req.bonus > ZERO and resp.bonus_tax is None:
            problems.append("bonus_tax is None but the request carries a bonus")

        # total_tax == federal + provincial + additional_tax (within a cent of rounding).
        expected_tax = resp.federal_tax + resp.provincial_tax + req.additional_tax
        if abs(resp.total_tax - expected_tax) > CENT:
            problems.append(
                f"total_tax {resp.total_tax} != federal+provincial+additional {expected_tax}"
            )

        # National CPP/EI/CPP2 cap ceilings (YTD + this period).
        if req.ytd_cpp + resp.cpp_total > caps.cpp_max_total + CENT:
            problems.append(
                f"CPP exceeds annual max: ytd {req.ytd_cpp} + {resp.cpp_total} "
                f"> {caps.cpp_max_total}"
            )
        if req.ytd_cpp2 + resp.cpp2 > caps.cpp2_max + CENT:
            problems.append(
                f"CPP2 exceeds annual max: ytd {req.ytd_cpp2} + {resp.cpp2} > {caps.cpp2_max}"
            )
        if req.ytd_ei + resp.ei_premium > caps.ei_max_premium + CENT:
            problems.append(
                f"EI exceeds annual max: ytd {req.ytd_ei} + {resp.ei_premium} "
                f"> {caps.ei_max_premium}"
            )
        # A fully-capped YTD stops further contribution entirely.
        if req.ytd_cpp >= caps.cpp_max_total and resp.cpp_total != ZERO:
            problems.append(f"CPP nonzero ({resp.cpp_total}) though YTD already at the annual max")
        if req.ytd_ei >= caps.ei_max_premium and resp.ei_premium != ZERO:
            problems.append(f"EI nonzero ({resp.ei_premium}) though YTD already at the annual max")

    return problems
