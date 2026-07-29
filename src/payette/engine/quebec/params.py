# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Quebec provincial income-tax parameters, edition-versioned.

The CRA does not publish Quebec provincial income tax (T4127 covers the federal
government and the non-Quebec provinces only), so — unlike QPP/QPP2/QPIP/Quebec-EI
which come from the CRA edition data — Quebec's provincial-tax parameters are
transcribed here from **Revenu Québec** guide *TP-1015.F-V, "Formulas to Calculate
Source Deductions and Contributions"*. Every figure cites its TP-1015.F-V page.

Finding #I (recorded for the session): Revenu Québec publishes these parameters
**only** in PDF guides (TP-1015.F-V / TP-1015.TI-V) and the interactive WebRAS /
downloadable WinRAS calculators — there is **no machine-readable (CSV/JSON/API)
feed**. A downloader analogous to :mod:`payette.engine.downloader` is therefore
not feasible; the ~a-dozen parameters are transcribed by hand into the
edition-versioned constants below (one edition per Revenu Québec January/July
reissue), and WebRAS/WinRAS is used as an interactive *validation oracle* only
(the way CRA PDOC validates the federal engine), never as a data source.

Editions are effective-date-versioned parallel to :mod:`payette.engine.editions`:
:func:`resolve_quebec_tax_params` returns the parameter set in effect for a pay
date, so a historical Quebec run reproduces exactly. New Revenu Québec
issues are *added*, never overwritten.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class QuebecTaxBracket(BaseModel):
    """One Quebec source-deduction income-tax bracket (TP-1015.F-V).

    The Quebec annual income tax on taxable income ``I`` is ``T * I - K`` for the
    bracket ``I`` falls in, where ``T`` is the marginal rate and ``K`` the constant
    that reconciles the marginal-rate line to the true progressive tax. Mirrors the
    federal/provincial ``TaxBracket`` shape used by the vendored engine. Frozen.

    Attributes:
        threshold: Lower bound of taxable income this bracket applies from (the
            bracket applies to ``I`` at or above ``threshold`` and below the next
            bracket's ``threshold``).
        rate: The marginal tax rate ``T`` for this bracket.
        constant: The constant ``K`` subtracted for this bracket.
    """

    model_config = ConfigDict(frozen=True)

    threshold: Decimal
    rate: Decimal
    constant: Decimal


class QuebecTaxParams(BaseModel):
    """Edition-versioned Revenu Québec provincial income-tax parameters.

    One instance per Revenu Québec source-deduction edition (e.g. TP-1015.F-V
    (2026-01)). Frozen so a resolved edition never changes. All monetary
    values are :class:`~decimal.Decimal`.

    Attributes:
        label: Edition label, ``"YYYY-MM"`` matching the Revenu Québec issue (e.g.
            ``"2026-01"``).
        effective_start: The date this edition takes effect. An edition applies to
            every pay date on or after its ``effective_start`` until a later
            edition's ``effective_start``.
        source: Human-readable citation of the guide edition transcribed.
        brackets: The source-deduction income-tax brackets (rate ``T`` + constant
            ``K``), ascending by threshold.
        basic_personal_amount: The default personal tax-credit base ``E1`` used
            when the employee has filed no TP-1015.3-V (form to claim deductions).
        credit_rate: The rate applied to the personal-amount credit base ``E`` in
            the annual-tax formula — the ``0.14`` in ``(0.14 * E)``.
        worker_deduction_rate: The "deduction for workers" rate applied to
            pay-period gross (the ``0.06`` in ``H = 0.06 * D``).
        worker_deduction_annual_max: The annual maximum of the deduction for
            workers (``H`` is capped at ``worker_deduction_annual_max / P``).
        federal_abatement: The Quebec federal abatement applied to basic federal
            tax ``T3`` for a Quebec employee (``T1 = T3 - abatement * T3``); 16.5 %
            for 2026 (CRA T4127 Step 3, "Only for employees in Quebec"). Threaded
            from the edition config residue rather than hard-coded in
            the calculator.
        ftq_rate: The Fonds de solidarité FTQ share-purchase credit rate (``Q``);
            15 % for 2026 (TP-1015.F-V).
        fondaction_rate: The Fondaction share-purchase credit rate (``Q1``); 15 %
            for 2026 (TP-1015.F-V).
    """

    model_config = ConfigDict(frozen=True)

    label: str
    effective_start: date
    source: str

    brackets: tuple[QuebecTaxBracket, ...]
    basic_personal_amount: Decimal
    credit_rate: Decimal
    worker_deduction_rate: Decimal
    worker_deduction_annual_max: Decimal
    federal_abatement: Decimal
    ftq_rate: Decimal
    fondaction_rate: Decimal


# ---------------------------------------------------------------------------
# TP-1015.F-V (2026-01) — transcribed 2026 Quebec source-deduction parameters.
#
# Source: Revenu Québec, "Formulas to Calculate Source Deductions and
# Contributions", TP-1015.F-V (2026-01), at
# https://www.revenuquebec.ca/documents/en/formulaires/tp/TP-1015.F-V(2026-01).pdf
#   - Bracket table (rate T, constant K):  p.5 ("Taxable income thresholds, income
#       tax rates and constants for 2026") and §2.1.1 Step 2, p.15.
#   - Basic personal amount E1 = $18,952:   p.5 and §2.1.1 Step 2, p.16.
#   - Personal-amount credit rate 0.14:     §2.1.1 Step 2, p.15 (the "(0.14 x E)" term).
#   - Deduction for workers (H) 6%, annual max $1,450:  p.6 and §2.1.1 Step 1, p.13.
#   - Federal Quebec abatement 16.5%:  CRA T4127 Step 3 ("Only for employees in Quebec").
#   - FTQ / Fondaction share-purchase credit rate 15%:  TP-1015.F-V.
# Rates are unchanged from 2025; thresholds/constants/amounts indexed at 2.05%.
# ---------------------------------------------------------------------------
_TP1015_F_V_2026_01 = QuebecTaxParams(
    label="2026-01",
    effective_start=date(2026, 1, 1),
    source="Revenu Québec TP-1015.F-V (2026-01), p.5 / §2.1.1",
    brackets=(
        QuebecTaxBracket(threshold=Decimal("0"), rate=Decimal("0.14"), constant=Decimal("0")),
        QuebecTaxBracket(
            threshold=Decimal("54345"), rate=Decimal("0.19"), constant=Decimal("2717")
        ),
        QuebecTaxBracket(
            threshold=Decimal("108680"), rate=Decimal("0.24"), constant=Decimal("8151")
        ),
        QuebecTaxBracket(
            threshold=Decimal("132245"), rate=Decimal("0.2575"), constant=Decimal("10465")
        ),
    ),
    basic_personal_amount=Decimal("18952"),
    credit_rate=Decimal("0.14"),
    worker_deduction_rate=Decimal("0.06"),
    worker_deduction_annual_max=Decimal("1450"),
    federal_abatement=Decimal("0.165"),
    ftq_rate=Decimal("0.15"),
    fondaction_rate=Decimal("0.15"),
)


# All recorded Revenu Québec source-deduction editions, oldest effective date
# first. New issues are appended, never overwritten.
QUEBEC_TAX_EDITIONS: tuple[QuebecTaxParams, ...] = (_TP1015_F_V_2026_01,)


class QuebecTaxParamsUnavailableError(Exception):
    """Raised when no Quebec tax edition is in effect for a requested pay date.

    Mirrors :class:`payette.engine.editions.NoEditionError`: the Quebec engine
    must stop rather than guess an edition or fall back to a wrong year.
    """


def resolve_quebec_tax_params(pay_date: date) -> QuebecTaxParams:
    """Return the Quebec income-tax parameters in effect for ``pay_date``.

    The in-effect edition is the one with the latest ``effective_start`` on or
    before ``pay_date`` — mirroring :func:`payette.engine.editions.resolve` for the
    CRA editions.

    Args:
        pay_date: The pay date to resolve Quebec parameters for.

    Returns:
        The :class:`QuebecTaxParams` in effect for ``pay_date``.

    Raises:
        QuebecTaxParamsUnavailableError: If no edition's ``effective_start`` is on
            or before ``pay_date`` — never guess or fall back.
    """
    candidates = [p for p in QUEBEC_TAX_EDITIONS if p.effective_start <= pay_date]
    if not candidates:
        raise QuebecTaxParamsUnavailableError(
            f"No Revenu Québec source-deduction edition is in effect for pay date "
            f"{pay_date.isoformat()}"
        )
    return max(candidates, key=lambda p: p.effective_start)
