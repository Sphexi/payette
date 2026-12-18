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
not feasible; the ~a-dozen parameters are transcribed by hand into each edition's
residue data (``quebec`` section), and WebRAS/WinRAS is used as an interactive
*validation oracle* only (the way CRA PDOC validates the federal engine), never as
a data source. A parameter set belongs to exactly one edition label.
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
