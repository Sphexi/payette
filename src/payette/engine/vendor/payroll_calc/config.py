"""Enums, constants, and province code mappings for CRA payroll deductions."""

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from pathlib import Path

YEAR = 2026
YR = "26"

CRA_DATA_PATH = Path(__file__).parent / "cra_data" / str(YEAR) / "csvs"


class Province(str, Enum):
    """Canadian provinces and territories (excluding Quebec for provincial tax)."""
    AB = "AB"
    BC = "BC"
    MB = "MB"
    NB = "NB"
    NL = "NL"
    NS = "NS"
    NT = "NT"
    NU = "NU"
    ON = "ON"
    PE = "PE"
    SK = "SK"
    YT = "YT"


class PayPeriod(int, Enum):
    """Standard pay period frequencies."""
    WEEKLY = 52
    BIWEEKLY = 26
    SEMI_MONTHLY = 24
    MONTHLY = 12


# CRA CSV filenames use non-standard province codes
PROVINCE_TO_CRA_CODE = {
    Province.AB: "ab",
    Province.BC: "bc",
    Province.MB: "mb",
    Province.NB: "nb",
    Province.NL: "nl",
    Province.NS: "ns",
    Province.NT: "nt",
    Province.NU: "nv",   # CRA uses 'nv' for Nunavut
    Province.ON: "on",
    Province.PE: "pei",  # CRA uses 'pei' for PEI
    Province.SK: "sk",
    Province.YT: "yt",
}

# CRA CSV province codes back to our enum (includes Federal)
CRA_CODE_TO_PROVINCE = {v: k for k, v in PROVINCE_TO_CRA_CODE.items()}

# Table 8.1 uses short codes without prefix
TABLE81_CODE_TO_PROVINCE = {
    "AB": Province.AB,
    "BC": Province.BC,
    "MB": Province.MB,
    "NB": Province.NB,
    "NL": Province.NL,
    "NS": Province.NS,
    "NT": Province.NT,
    "NU": Province.NU,
    "ON": Province.ON,
    "PE": Province.PE,
    "SK": Province.SK,
    "YT": Province.YT,
}

# ---------------------------------------------------------------------------
# Formula residue (Session 27) — the PDF-transcribed Step-5 constants the engine
# reads from the resolved edition config instead of hard-coding here. Payette's
# calculation boundary (``engine.interface``) builds a ``FormulaResidue`` from the
# edition's ``tax_config.json`` (or the cited defaults for a CSV-only edition) and
# passes it into :func:`...calculator.calculate`, which threads the values into the
# province-specific / credit formulas. Keeping this as a plain dataclass (no
# Pydantic / config import) preserves the vendored core's self-containment: the
# boundary does the config translation, exactly as it does for the request model.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OntarioHealthPremiumTier:
    """One graduated Ontario Health Premium tier (T4127 Step 5, ``ontario_v2``).

    The premium for annual taxable income ``A`` in this tier is
    ``min(cap, base + rate * (A - lower))`` where ``lower`` is the previous tier's
    ``upper``. ``upper`` is ``None`` for the open-ended top tier.
    """

    upper: Decimal | None
    base: Decimal
    rate: Decimal
    cap: Decimal


@dataclass(frozen=True)
class FormulaResidue:
    """The Step-5 residue constants threaded into the vendored formulas (Session 27).

    Every value is edition-sourced (from the resolved ``tax_config.json`` or the
    cited defaults) and supplied by :mod:`payette.engine.interface`; the vendored
    formulas take these as parameters instead of module-level literals so a
    future-year config recalculates faithfully (CLAUDE.md Rule 3 / Rule 11).

    Attributes:
        federal_lowest_rate: The lowest federal tax rate ``R1`` used in the K2/K4
            credits (edition-sourced from the federal brackets, not hard-coded).
        ontario_health_premium_tiers: The Ontario Health Premium graduated schedule.
        bc_reduction_low: BC tax-reduction lower breakpoint.
        bc_reduction_high: BC tax-reduction upper breakpoint.
        bc_reduction_rate: BC tax-reduction taper rate.
        alberta_k5p_threshold: Alberta K5P supplemental-credit threshold.
        alberta_k5p_rate: Alberta K5P supplemental-credit rate.
        yukon_k4p_rate: Yukon Canada-Employment-Amount credit rate (K4P).
    """

    federal_lowest_rate: Decimal
    ontario_health_premium_tiers: tuple[OntarioHealthPremiumTier, ...]
    bc_reduction_low: Decimal
    bc_reduction_high: Decimal
    bc_reduction_rate: Decimal
    alberta_k5p_threshold: Decimal
    alberta_k5p_rate: Decimal
    yukon_k4p_rate: Decimal
