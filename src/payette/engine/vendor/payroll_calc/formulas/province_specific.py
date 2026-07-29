"""Province-specific tax adjustments (V1, V2, S, LCP).

From T4127 Step 5.

The graduated Ontario Health Premium schedule and the BC tax-reduction breakpoints
are edition-sourced (Session 27): they are supplied as parameters from the resolved
edition config's residue (``OntarioHealthPremiumTier`` / the ``bc_tax_reduction``
constants) rather than hard-coded here, so a future-year config recalculates
faithfully (CLAUDE.md Rule 3 / Rule 11).
"""

from decimal import Decimal

from ..config import OntarioHealthPremiumTier
from ..data.schema import JurisdictionParams

ZERO = Decimal(0)


# ── Ontario ────────────────────────────────────────────────────────────

def ontario_v1(T4: Decimal, params: JurisdictionParams) -> Decimal:
    """Ontario surtax.

    V1 tiers (from Table 8.2):
      20% of (T4 - $5,818) where T4 > $5,818
      36% of (T4 - $7,446) where T4 > $7,446
    """
    v1 = ZERO
    for tier in params.v1_tiers:
        if T4 > tier.threshold:
            v1 += tier.rate * (T4 - tier.threshold)
    return v1


def ontario_v2(A: Decimal, tiers: tuple[OntarioHealthPremiumTier, ...]) -> Decimal:
    """Ontario Health Premium (OHP).

    Graduated schedule based on annual taxable income ``A``. Each tier applies for
    ``A`` up to its ``upper`` bound (the open-ended top tier has ``upper=None``) and
    yields ``min(cap, base + rate * (A - lower))`` where ``lower`` is the previous
    tier's ``upper`` (``0`` for the first). The tiers are edition-sourced from the
    config residue (Session 27), not hard-coded.
    """
    lower = ZERO
    for tier in tiers:
        if tier.upper is None or A <= tier.upper:
            return min(tier.cap, tier.base + tier.rate * (A - lower))
        lower = tier.upper
    # The residue always defines an open-ended top tier (upper=None); reaching here
    # would mean a malformed schedule, so fall through to no premium.
    return ZERO


def ontario_s(T4: Decimal, V1: Decimal, S2: Decimal, Y: Decimal = ZERO) -> Decimal:
    """Ontario tax reduction.

    S = min(T4 + V1, 2 × (S2 + Y) - (T4 + V1))
    If negative, S = 0.

    Note: OHP (V2) is NOT reduced by S.
    """
    combined = T4 + V1
    reduction = Decimal(2) * (S2 + Y) - combined
    return max(ZERO, min(combined, reduction))


# ── British Columbia ──────────────────────────────────────────────────

def bc_s(A: Decimal, T4: Decimal, S2: Decimal, low: Decimal, high: Decimal, rate: Decimal) -> Decimal:
    """BC tax reduction.

    Where A <= ``low``: S = min(T4, S2)
    Where ``low`` < A <= ``high``: S = min(T4, S2 - (A - low) × rate)
    Where A > ``high``: S = 0

    ``low`` ($25,570), ``high`` ($41,722), and ``rate`` (3.56%) for 2026 are
    edition-sourced from the config residue (``bc_tax_reduction``), not hard-coded
    — Session 27.
    """
    if A <= low:
        return min(T4, S2)
    if A <= high:
        return min(T4, max(ZERO, S2 - (A - low) * rate))
    return ZERO
