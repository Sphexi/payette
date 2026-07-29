"""Steps 4-5 — Provincial/territorial tax (T4, T2)."""

from decimal import Decimal

from ..config import FormulaResidue, Province
from ..data.schema import TaxBracket, JurisdictionParams
from . import province_specific as ps

ZERO = Decimal(0)


def _find_bracket(A: Decimal, brackets: list[TaxBracket]) -> TaxBracket:
    """Find the applicable provincial tax bracket for annual taxable income A."""
    applicable = brackets[0]
    for bracket in brackets:
        if A >= bracket.threshold:
            applicable = bracket
        else:
            break
    return applicable


def calc_t4(
    A: Decimal,
    brackets: list[TaxBracket],
    K1P: Decimal,
    K2P: Decimal,
    K3P: Decimal = ZERO,
    K4P: Decimal = ZERO,
    K5P: Decimal = ZERO,
) -> Decimal:
    """Calculate basic provincial tax (T4).

    T4 = (V × A) - KP - K1P - K2P - K3P - K4P - K5P
    Floor at 0.
    """
    bracket = _find_bracket(A, brackets)
    T4 = bracket.rate * A - bracket.constant - K1P - K2P - K3P - K4P - K5P
    return max(ZERO, T4)


def _require_s2(params: JurisdictionParams, province: Province) -> Decimal:
    """Return the tax-reduction basic amount ``S2`` from edition data (Rule 11).

    ``S2`` is CSV-sourced (Table 8.2); Ontario and BC are the only jurisdictions
    that use it. A missing value raises rather than falling back to an invented
    literal (Session 27 removed the former ``$300``/``$575`` in-code fallbacks).
    """
    if params.s2 is None:
        raise ValueError(
            f"{province.value} tax-reduction basic amount (S2) is missing from the "
            "edition data; cannot compute the provincial tax reduction"
        )
    return params.s2


def calc_t2(
    A: Decimal,
    T4: Decimal,
    province: Province,
    params: JurisdictionParams,
    residue: FormulaResidue,
    P: int = 1,
    LCP: Decimal = ZERO,
    Y: Decimal = ZERO,
) -> Decimal:
    """Calculate annual provincial tax (T2).

    T2 = T4 + V1 + V2 - S - P × LCP
    Floor at 0.

    Province-specific components:
      - Ontario: V1 (surtax), V2 (OHP), S (tax reduction)
      - BC: S (tax reduction)
      - Others: V1=V2=S=0

    ``residue`` supplies the edition-sourced Ontario Health Premium tiers and BC
    tax-reduction breakpoints (Session 27); ``S2`` comes from CSV edition data.
    """
    V1 = ZERO
    V2 = ZERO
    S = ZERO
    p = Decimal(P)

    if province == Province.ON:
        V1 = ps.ontario_v1(T4, params)
        V2 = ps.ontario_v2(A, residue.ontario_health_premium_tiers)
        S2 = _require_s2(params, province)
        S = ps.ontario_s(T4, V1, S2, Y)

    elif province == Province.BC:
        S2 = _require_s2(params, province)
        S = ps.bc_s(
            A,
            T4,
            S2,
            residue.bc_reduction_low,
            residue.bc_reduction_high,
            residue.bc_reduction_rate,
        )

    T2 = T4 + V1 + V2 - S - p * LCP
    return max(ZERO, T2)
