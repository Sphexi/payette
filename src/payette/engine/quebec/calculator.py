# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Quebec per-period calculation — QPP/QPP2, QPIP, Quebec tax, federal-for-Quebec.

The Quebec engine's numeric core. It is reached only through
:func:`payette.engine.interface.calculate`; this module imports the
vendored T4127 formula helpers (permitted inside :mod:`payette.engine`) and reuses
the ones that are identical for Quebec, so the validated federal math is not
re-implemented:

* **QPP** (base + first additional) reuses ``calc_cpp_period`` with the edition's
  **QPP** parameters (``CraData.qpp``, T4127 Tables 8.3-8.5, QPP rows).
* **QPP2** (second additional) reuses ``calc_cpp2_period`` with ``CraData.qpp``.
* **Quebec EI** reuses ``calc_ei_period`` with the edition's **Quebec** EI
  parameters (``CraData.ei_qc``, the reduced Quebec rate).
* **Federal income tax for a Quebec employee** reuses ``calc_annual_taxable_income``
  / ``calc_t3`` / ``calc_t1``, with the Quebec **Factor K2 (K2Q)** and the **16.5 %
  Quebec abatement** (``calc_t1(is_quebec=True, abatement=0.165)``).

Only two things are genuinely Quebec-specific and authored here:

1. **QPIP** — the Québec Parental Insurance Plan premium (no federal analogue).
2. **Quebec provincial income tax** — the Revenu Québec source-deduction "T"
   formula (TP-1015.F-V §2.1.1), which the CRA engine does not compute.

Provenance for every number is in :mod:`payette.engine.quebec.params` (Quebec tax)
and the edition CRA data (QPP/QPIP/Quebec-EI). K2Q and the abatement are CRA
T4127 (122nd/123rd edition, 2026); see the citations inline. Money is
:class:`~decimal.Decimal` throughout with CRA/RQ rounding.

Scope note: the **regular payment** path is implemented. A
non-periodic **bonus/retroactive** payment for a Quebec employee follows the
Revenu Québec bonus methods (TP-1015.F-V §2.1.2 / Appendix 2), which are not yet
implemented; :func:`calculate_quebec` raises rather than guess. Likewise
the employee's Quebec personal-amount ``E`` defaults to the edition basic personal
amount; wiring a per-employee TP-1015.3-V amount is a later (UI) concern.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, ConfigDict

from payette.engine.quebec.params import QuebecTaxBracket, QuebecTaxParams
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.engine.vendor.payroll_calc.formulas.annual_income import calc_annual_taxable_income
from payette.engine.vendor.payroll_calc.formulas.cpp import (
    calc_cpp2_period,
    calc_cpp_period,
    calc_f5,
    calc_f5a_f5b,
)
from payette.engine.vendor.payroll_calc.formulas.credits import (
    calc_k1,
    calc_k2,
    calc_k4,
    get_claim_code,
)
from payette.engine.vendor.payroll_calc.formulas.ei import calc_ei_period
from payette.engine.vendor.payroll_calc.formulas.federal_tax import calc_t1, calc_t3
from payette.engine.vendor.payroll_calc.rounding import round_tax

ZERO = Decimal(0)
_ONE_CENT = Decimal("0.01")
_WHOLE_DOLLAR = Decimal("1")


class QuebecEngineError(Exception):
    """Base class for Quebec-engine errors."""


class QuebecBonusNotSupportedError(QuebecEngineError):
    """Raised when a bonus/retroactive Quebec payment is requested (not yet built).

    The Revenu Québec bonus/retroactive methods (TP-1015.F-V §2.1.2) are not yet
    implemented; the engine refuses rather than invent a method.
    """


class QuebecCalcResult(BaseModel):
    """Payette-owned result of one Quebec per-period calculation.

    Independent of :class:`payette.engine.interface.DeductionResponse` (which lives
    in ``interface`` and would create an import cycle); the boundary maps these
    fields into the Payette-owned response. All monetary fields are
    :class:`~decimal.Decimal`, already CRA/RQ-rounded. Frozen.

    Attributes:
        federal_tax: Federal income tax this period (with the Quebec abatement).
        quebec_tax: Quebec provincial income tax this period.
        total_tax: ``federal_tax + quebec_tax`` (the Quebec ``L`` sits in quebec_tax).
        qpp_total: Total QPP contribution this period (base + first additional).
        qpp_base_portion: Base portion of ``qpp_total`` (for audit; used in K2Q).
        qpp2: Second additional QPP (QPP2) contribution this period.
        quebec_ei: EI premium this period at the reduced Quebec rate.
        qpip: Employee QPIP premium this period.
        annual_taxable_income: Federal annual taxable income ``A``.
        basic_federal_tax: Basic federal tax ``T3`` (before abatement).
        annual_federal_tax: Annual federal tax ``T1`` (after abatement).
        annual_quebec_tax: Annual Quebec income tax ``Y``.
    """

    model_config = ConfigDict(frozen=True)

    federal_tax: Decimal
    quebec_tax: Decimal
    total_tax: Decimal

    qpp_total: Decimal
    qpp_base_portion: Decimal
    qpp2: Decimal
    quebec_ei: Decimal
    qpip: Decimal

    annual_taxable_income: Decimal
    basic_federal_tax: Decimal
    annual_federal_tax: Decimal
    annual_quebec_tax: Decimal


def _find_quebec_bracket(
    income: Decimal, brackets: tuple[QuebecTaxBracket, ...]
) -> QuebecTaxBracket:
    """Return the Quebec bracket that annual taxable income ``income`` falls in."""
    applicable = brackets[0]
    for bracket in brackets:
        if income >= bracket.threshold:
            applicable = bracket
        else:
            break
    return applicable


def _qpip_premium(insurable: Decimal, qpip_max: Decimal, rate: Decimal, ytd: Decimal) -> Decimal:
    """Employee QPIP premium for the period (TP-1015.F-V §4.1).

    ``Ap = lesser of (max - ytd) and (rate x insurable)``, rounded to the nearest
    cent (round half up); a strictly-positive premium withholds at least $0.01.
    QPIP has no basic exemption — the premium applies from the first dollar.
    """
    premium = min(max(ZERO, qpip_max - ytd), rate * insurable)
    # round_tax comes from the untyped vendored engine (Any); it returns a cent-
    # rounded Decimal, so annotate the receiver to keep the typed result.
    rounded: Decimal = round_tax(premium)
    if premium > ZERO and rounded < _ONE_CENT:
        return _ONE_CENT
    return rounded


def _factor_k2q(
    qpp_total: Decimal,
    quebec_ei: Decimal,
    qpip: Decimal,
    P: int,
    cra: CraData,
    PM: int,
) -> Decimal:
    """Federal Factor K2Q — the CRA credit for base QPP + Quebec EI + QPIP.

    CRA T4127 (2026), "Factor K2 — Only for employees in Quebec"::

        K2Q = 0.14 x min(P x C_base,  base-QPP max)
            + 0.14 x min(P x EI,      Quebec-EI max)
            + 0.14 x min(P x QPIP,    QPIP max)

    The first two terms are exactly the ordinary ``calc_k2`` evaluated with the
    edition's **QPP** and **Quebec-EI** parameters (the base-QPP isolation
    ``C x base_rate/total_rate`` and the ``max_base x PM/12`` cap are identical);
    the third QPIP term is Quebec-only and added here. Only the **base** QPP earns
    the credit — the first-additional and QPP2 portions are deductions against
    income (via ``F5A``/``CSA``), not K2Q terms.
    """
    if cra.qpp is None or cra.ei_qc is None or cra.qpip is None:
        raise QuebecEngineError("Factor K2Q requires the QPP, Quebec-EI, and QPIP tables")
    lowest_rate = cra.federal.brackets[0].rate
    # calc_k2 and the CRA data fields come from the untyped vendored engine (Any);
    # the arithmetic yields a Decimal, so annotate the result to keep the type.
    k2_qpp_ei = calc_k2(qpp_total, quebec_ei, P, cra.qpp, cra.ei_qc, lowest_rate, PM=PM)
    qpip_annual = min(Decimal(P) * qpip, cra.qpip.max_employee_premium)
    k2q: Decimal = k2_qpp_ei + lowest_rate * qpip_annual
    return k2q


def calculate_quebec(
    *,
    P: int,
    gross: Decimal,
    pensionable: Decimal,
    insurable: Decimal,
    federal_claim_code: int,
    rpp: Decimal,
    union_dues: Decimal,
    prescribed_zone: Decimal,
    annual_deductions: Decimal,
    additional_tax: Decimal,
    bonus: Decimal,
    ytd_cpp: Decimal,
    ytd_cpp2: Decimal,
    ytd_ei: Decimal,
    ytd_pensionable: Decimal,
    ytd_qpip: Decimal,
    cpp_months: int,
    cra: CraData,
    qc_params: QuebecTaxParams,
    e_amount: Decimal | None = None,
    ftq_shares_period: Decimal = ZERO,
    fondaction_shares_period: Decimal = ZERO,
) -> QuebecCalcResult:
    """Compute one Quebec employee's per-period deductions.

    Reuses the vendored QPP/EI/federal-income formulas and adds QPIP and the
    Revenu Québec provincial income-tax formula. See the module docstring for the
    source of each component. Only the regular-payment path is supported.

    Args:
        P: Pay periods per year (52/26/24/12).
        gross: Gross remuneration for the period (``G`` / ``I``).
        pensionable: Pensionable earnings for QPP (``PI``).
        insurable: Insurable earnings for EI/QPIP (``IE``).
        federal_claim_code: Federal TD1 claim code (drives K1).
        rpp: RPP/RRSP contributions for the period (federal ``F`` / Quebec ``F``).
        union_dues: Union dues for the period (federal ``U1``).
        prescribed_zone: Annual prescribed-zone deduction (federal ``HD``).
        annual_deductions: Other annual deductions (federal ``F1``).
        additional_tax: Additional tax to withhold per period (Quebec ``L``).
        bonus: Non-periodic payment; **must be 0** (bonus path not yet built).
        ytd_cpp: YTD QPP contributions (``D``).
        ytd_cpp2: YTD QPP2 contributions (``D2``).
        ytd_ei: YTD Quebec EI premiums (``D1``).
        ytd_pensionable: YTD pensionable earnings (``PIYTD``).
        ytd_qpip: YTD QPIP premiums (for the annual QPIP maximum).
        cpp_months: Months QPP is required (``PM``), 1-12.
        cra: The edition's parsed CRA data (carries QPP/Quebec-EI/QPIP + federal).
        qc_params: The Quebec provincial-tax parameters in effect.
        e_amount: The Quebec personal-amount credit base ``E``; defaults to the
            edition basic personal amount when ``None``.
        ftq_shares_period: Fonds de solidarité FTQ share purchase this period
            (Quebec ``Q``); credited at 15%.
        fondaction_shares_period: Fondaction share purchase this period (``Q1``).

    Returns:
        The :class:`QuebecCalcResult`.

    Raises:
        QuebecBonusNotSupportedError: If ``bonus`` is non-zero.
    """
    if bonus != ZERO:
        raise QuebecBonusNotSupportedError(
            "Quebec bonus/retroactive source deductions (TP-1015.F-V §2.1.2) are "
            "not yet implemented; only regular payments are supported."
        )
    if cra.qpp is None or cra.ei_qc is None or cra.qpip is None:
        raise QuebecEngineError(
            "Quebec engine requires the edition's QPP, Quebec-EI, and QPIP tables"
        )

    p = Decimal(P)

    # ── QPP (base + first additional) and QPP2 — reuse the vendored CPP formulas
    #    with the edition's QPP parameters. ──
    qpp_total, qpp_base = calc_cpp_period(
        pi=pensionable, P=P, cpp=cra.qpp, D=ytd_cpp, PM=cpp_months
    )
    qpp2 = calc_cpp2_period(
        pi=pensionable, P=P, cpp=cra.qpp, piytd=ytd_pensionable, D2=ytd_cpp2, PM=cpp_months
    )

    # F5 / F5A — additional (non-base) QPP contribution deducted from taxable
    # income (federal A and Quebec I). = C x (first_additional_rate/total_rate) + C2.
    f5 = calc_f5(qpp_total, qpp2, cra.qpp)
    f5a, _f5b = calc_f5a_f5b(f5, pensionable, bonus)

    # ── EI at the reduced Quebec rate, and QPIP. ──
    quebec_ei = calc_ei_period(ie=insurable, ei=cra.ei_qc, D1=ytd_ei)
    qpip = _qpip_premium(insurable, cra.qpip.max_employee_premium, cra.qpip.employee_rate, ytd_qpip)
    # The employer QPIP premium is computed in the remittance path from the
    # employee premium (payette.engine.interface.quebec_employer_qpip), not here —
    # employer-side amounts live in the remittance path.

    # ── Federal income tax for a Quebec employee (with K2Q + 16.5% abatement). ──
    a_fed = calc_annual_taxable_income(
        P=P, I=gross, F=rpp, F5A=f5a, U1=union_dues, HD=prescribed_zone, F1=annual_deductions
    )
    if a_fed < ZERO:
        a_fed = ZERO
    fed_cc = get_claim_code(cra.federal_claim_codes, federal_claim_code)
    k1 = calc_k1(fed_cc)
    k2q = _factor_k2q(qpp_total, quebec_ei, qpip, P, cra, cpp_months)
    if cra.federal.cea is None:
        raise QuebecEngineError(
            "edition data is missing the federal Canada Employment Amount (CEA)"
        )
    k4 = calc_k4(a_fed, cra.federal.cea, cra.federal.brackets[0].rate)
    t3 = calc_t3(a_fed, cra.federal.brackets, k1, k2q, K4=k4)
    t1 = calc_t1(t3, P=P, is_quebec=True, abatement=qc_params.federal_abatement)
    federal_tax = round_tax(t1 / p)

    # ── Quebec provincial income tax (Revenu Québec TP-1015.F-V §2.1.1). ──
    e = qc_params.basic_personal_amount if e_amount is None else e_amount
    e = e.quantize(_WHOLE_DOLLAR, rounding=ROUND_HALF_UP)

    # H — "deduction for workers": 6% of period gross, capped at the annual max / P.
    h = round_tax(
        min(qc_params.worker_deduction_rate * gross, qc_params.worker_deduction_annual_max / p)
    )
    # CSA — additional-QPP deduction (no lump sum ⇒ CSA = CS = F5), to a cent.
    csa = round_tax(f5)

    # Step 1 — annual taxable income I.
    i_qc = p * (gross - rpp - h - csa)
    if i_qc < ZERO:
        i_qc = ZERO

    # Step 2 — annual Quebec income tax Y.
    bracket = _find_quebec_bracket(i_qc, qc_params.brackets)
    ftq_credit = qc_params.ftq_rate * p * ftq_shares_period
    fondaction_credit = qc_params.fondaction_rate * p * fondaction_shares_period
    y = (
        bracket.rate * i_qc
        - bracket.constant
        - qc_params.credit_rate * e
        - ftq_credit
        - fondaction_credit
    )
    if y < ZERO:
        y = ZERO

    # Step 3 — Quebec income tax to withhold this period (L applied here). Revenu
    # Québec rounds only the final per-period amount A, so the full-precision annual
    # Y is divided here; ``annual_quebec_tax`` below stores Y rounded to a cent for
    # audit only (the two may differ by up to a cent — the withholding uses Y/P).
    quebec_tax = y / p + additional_tax
    if quebec_tax < ZERO:
        quebec_tax = ZERO
    quebec_tax = round_tax(quebec_tax)

    total_tax = federal_tax + quebec_tax

    return QuebecCalcResult(
        federal_tax=federal_tax,
        quebec_tax=quebec_tax,
        total_tax=total_tax,
        qpp_total=qpp_total,
        qpp_base_portion=round_tax(qpp_base),
        qpp2=qpp2,
        quebec_ei=quebec_ei,
        qpip=qpip,
        annual_taxable_income=round_tax(a_fed),
        basic_federal_tax=round_tax(t3),
        annual_federal_tax=round_tax(t1),
        annual_quebec_tax=round_tax(y),
    )
