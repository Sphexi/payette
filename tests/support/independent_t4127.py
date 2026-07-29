"""Independent second implementation of the CRA T4127 (2026) deduction math.

Used as a cross-check against the calculation-engine boundary. This
is a **deliberately separate** implementation of the payroll-deduction formulas,
written from the T4127 formula text — *not* copied from the vendored engine under
``src/payette/engine/vendor``. It has its own minimal CSV parser and its own
formula code so that agreement between it and the boundary
(:func:`payette.engine.interface.calculate`), penny-for-penny across a matrix of
provinces / pay periods / claim codes / incomes spanning the CPP/EI caps, is real
evidence — two independent programs computing the same statutory numbers — rather
than a tautology.

Scope: CPP base +
first-additional, CPP2, EI, the full **federal** tax path, and the **Ontario**
provincial path (brackets, credits, surtax, health premium, tax reduction) — ON
is the operator's province and exercises the hardest provincial path.

Modelling choices are matched to the T4127 so the two implementations are
comparable:

* Claim-code credits ``K1`` / ``K1P`` are taken from the CRA claim-code CSVs,
  which are computed by CRA *using the maximum BPA* (the table titles say so).
  This matches what the boundary does — and, verified against CRA PDOC,
  it is **correct for source deductions**: PDOC does *not*
  apply the high-income BPAF/BPAYT/BPAMB clawback in the payroll withholding
  calculation (the reduction reconciles on the employee's T1 return). Both
  implementations therefore use the maximum BPA at every income level; see
  ``documentation/engine-validation.md``.
* All money is :class:`~decimal.Decimal`; CRA rounding is round-half-up to the
  cent, except the CPP basic exemption per period (truncated) and the
  "no rounding on the division" ratios, per T4127 Chapter 1.

This module is test-support code; it is never imported by the application.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path

ZERO = Decimal(0)
CENT = Decimal("0.01")
TWELVE = Decimal(12)


def _round_cent(v: Decimal) -> Decimal:
    """Round to the nearest cent, half up (T4127 tax/CPP/EI rule)."""
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def _trunc_cent(v: Decimal) -> Decimal:
    """Truncate to the cent (T4127 CPP basic-exemption-per-period rule)."""
    return v.quantize(CENT, rounding=ROUND_DOWN)


def _dec(raw: str) -> Decimal | None:
    """Parse a CRA-formatted number cell to Decimal, or None if not a number.

    Handles thousands commas, a stray ``$``, BOM, trailing footnote markers
    (``*``), and the various empty/placeholder tokens. Independent of the
    vendored loader's parser.
    """
    s = raw.strip().replace("﻿", "").replace(",", "").replace("$", "").rstrip("*").strip()
    if not s or s in ("No claim amount", "�", "-"):
        return None
    try:
        return Decimal(s)
    except (ArithmeticError, ValueError):
        return None


def _read(path: Path) -> list[list[str]]:
    """Read a CRA CSV, tolerating BOM/UTF-8 then Windows-1252 (independent read)."""
    try:
        with path.open(encoding="utf-8-sig") as fh:
            return list(csv.reader(fh))
    except UnicodeDecodeError:
        with path.open(encoding="cp1252") as fh:
            return list(csv.reader(fh))


@dataclass(frozen=True)
class Bracket:
    """One tax bracket: values of income ``>= threshold`` use ``rate`` and ``constant``."""

    threshold: Decimal
    rate: Decimal
    constant: Decimal


@dataclass
class Params:
    """The 2026 CRA parameters this cross-check needs, parsed from the CSVs."""

    # CPP
    cpp_ympe: Decimal = ZERO
    cpp_exemption: Decimal = ZERO
    cpp_total_rate: Decimal = ZERO
    cpp_max_total: Decimal = ZERO
    cpp_base_rate: Decimal = ZERO
    cpp_max_base: Decimal = ZERO
    cpp_first_addl_rate: Decimal = ZERO
    cpp2_rate: Decimal = ZERO
    cpp2_max: Decimal = ZERO
    # EI
    ei_rate: Decimal = ZERO
    ei_max_premium: Decimal = ZERO
    # Federal
    fed_brackets: list[Bracket] = field(default_factory=list)
    fed_cea: Decimal = ZERO
    fed_k1: dict[int, Decimal] = field(default_factory=dict)
    # Ontario
    on_brackets: list[Bracket] = field(default_factory=list)
    on_k1p: dict[int, Decimal] = field(default_factory=dict)
    on_s2: Decimal = Decimal("300")
    on_surtax: list[tuple[Decimal, Decimal]] = field(default_factory=list)  # (threshold, rate)


def _load_brackets_row_group(rows: list[list[str]], label: str) -> list[Bracket]:
    """Parse a Table 8.1 three-row (A / R|V / K|KP) group for one jurisdiction."""
    for i, row in enumerate(rows):
        if row and row[0].strip() == label:
            thresholds = [_dec(c) for c in row[2:]]
            rates = [_dec(c) for c in rows[i + 1][2:]]
            consts = [_dec(c) for c in rows[i + 2][2:]]
            out: list[Bracket] = []
            for t, r, k in zip(thresholds, rates, consts, strict=False):
                if t is None or r is None or k is None:
                    continue
                out.append(Bracket(threshold=t, rate=r, constant=k))
            return out
    raise AssertionError(f"jurisdiction {label!r} not found in Table 8.1")


def _load_claim_codes(path: Path) -> dict[int, Decimal]:
    """Parse a claim-code CSV to ``{code: K1}`` (column 5 is Option-1 K1/K1P)."""
    out: dict[int, Decimal] = {}
    for row in _read(path)[2:]:
        if len(row) < 5:
            continue
        code = _dec(row[0])
        if code is None:
            continue
        out[int(code)] = _dec(row[4]) or ZERO
    return out


def load_params(data_dir: Path) -> Params:
    """Parse the 2026-01 CRA CSVs in ``data_dir`` into :class:`Params`.

    A hand-rolled reader, independent of the vendored loader, extracting only the
    federal + Ontario + CPP + EI values this cross-check needs.
    """
    p = Params()

    ttl = _read(data_dir / "cpp-qpp-ttl-01-26e.csv")
    cpp_row = next(r for r in ttl if r and r[0].startswith("CPP ("))
    p.cpp_ympe = _dec(cpp_row[1]) or ZERO
    p.cpp_exemption = _dec(cpp_row[2]) or ZERO
    p.cpp_total_rate = _dec(cpp_row[4]) or ZERO
    p.cpp_max_total = _dec(cpp_row[5]) or ZERO

    br = _read(data_dir / "cpp-qpp-br-01-26e.csv")
    base_row = next(r for r in br if r and r[0].startswith("CPP ("))
    p.cpp_base_rate = _dec(base_row[2]) or ZERO
    p.cpp_max_base = _dec(base_row[3]) or ZERO

    addl = _read(data_dir / "cpp-qpp-addntl-01-26e.csv")
    addl_row = next(r for r in addl if r and r[0].startswith("CPP ("))
    p.cpp_first_addl_rate = _dec(addl_row[2]) or ZERO

    scnd = _read(data_dir / "cpp-qpp-scnd-addntl-01-26e.csv")
    scnd_row = next(r for r in scnd if r and r[0].startswith("CPP ("))
    p.cpp2_rate = _dec(scnd_row[4]) or ZERO
    p.cpp2_max = _dec(scnd_row[5]) or ZERO

    ei = _read(data_dir / "ei-01-26e.csv")
    ei_row = next(r for r in ei if r and r[0].startswith("Canada"))
    p.ei_rate = _dec(ei_row[2]) or ZERO
    p.ei_max_premium = _dec(ei_row[4]) or ZERO

    brackets_csv = _read(data_dir / "rtsncmtrshldcnstnt-01-26e.csv")
    p.fed_brackets = _load_brackets_row_group(brackets_csv, "Federal")
    p.on_brackets = _load_brackets_row_group(brackets_csv, "ON")

    other = _read(data_dir / "thrrtsmnts-01-26e.csv")
    for i, row in enumerate(other):
        if row and row[0].strip() == "Federal":
            p.fed_cea = _dec(row[5]) or ZERO
        if row and row[0].strip() == "ON":
            p.on_s2 = _dec(row[6]) or Decimal("300")
            # ON surtax tiers live in the ON row + the blank-label continuation
            # rows beneath it, in columns 7 (threshold) and 8 (rate).
            j = i
            while j < len(other) and (j == i or not other[j][0].strip()):
                t = _dec(other[j][7]) if len(other[j]) > 7 else None
                r = _dec(other[j][8]) if len(other[j]) > 8 else None
                if t is not None and r is not None and r > ZERO:
                    p.on_surtax.append((t, r))
                j += 1

    p.fed_k1 = _load_claim_codes(data_dir / "cc-fd-01-26e.csv")
    p.on_k1p = _load_claim_codes(data_dir / "cc-on-01-26e.csv")
    return p


def _bracket_for(a: Decimal, brackets: list[Bracket]) -> Bracket:
    """Return the applicable bracket for annual taxable income ``a``."""
    chosen = brackets[0]
    for b in brackets:
        if a >= b.threshold:
            chosen = b
        else:
            break
    return chosen


def _ontario_health_premium(a: Decimal) -> Decimal:
    """Ontario Health Premium (V2), the T4127 six-tier graduated schedule on A."""
    if a <= Decimal("20000"):
        return ZERO
    if a <= Decimal("36000"):
        return min(Decimal("300"), Decimal("0.06") * (a - Decimal("20000")))
    if a <= Decimal("48000"):
        return min(Decimal("450"), Decimal("300") + Decimal("0.06") * (a - Decimal("36000")))
    if a <= Decimal("72000"):
        return min(Decimal("600"), Decimal("450") + Decimal("0.25") * (a - Decimal("48000")))
    if a <= Decimal("200000"):
        return min(Decimal("750"), Decimal("600") + Decimal("0.25") * (a - Decimal("72000")))
    return min(Decimal("900"), Decimal("750") + Decimal("0.25") * (a - Decimal("200000")))


@dataclass(frozen=True)
class Result:
    """Independent per-period results, comparable to ``DeductionResponse`` fields."""

    federal_tax: Decimal
    provincial_tax: Decimal
    total_tax: Decimal
    cpp_total: Decimal
    cpp2: Decimal
    ei_premium: Decimal
    total_deductions: Decimal


def calculate_ontario(
    params: Params,
    *,
    gross: Decimal,
    pay_period: int,
    federal_claim_code: int = 1,
    provincial_claim_code: int = 1,
    ytd_cpp: Decimal = ZERO,
    ytd_cpp2: Decimal = ZERO,
    ytd_ei: Decimal = ZERO,
    ytd_pensionable: Decimal = ZERO,
    rpp: Decimal = ZERO,
    union_dues: Decimal = ZERO,
    additional_tax: Decimal = ZERO,
    cpp_months: int = 12,
) -> Result:
    """Compute per-period deductions for an **Ontario** employee, independently.

    Covers CPP/CPP2/EI, the federal path (Steps 1-3, 6) and the Ontario
    provincial path (Steps 4-5 with surtax/health-premium/reduction). No bonus,
    no prescribed-zone/annual-deduction inputs (out of this cross-check's scope).
    """
    p = Decimal(pay_period)
    pm = Decimal(cpp_months)
    pi = gross
    ie = gross

    # ── CPP base + first additional ──
    exemption_period = _trunc_cent(params.cpp_exemption / p)
    cpp_total = min(
        max(ZERO, params.cpp_max_total * (pm / TWELVE) - ytd_cpp),
        max(ZERO, params.cpp_total_rate * (pi - exemption_period)),
    )
    cpp_total = _round_cent(cpp_total)
    cpp_base = cpp_total * (params.cpp_base_rate / params.cpp_total_rate)  # no rounding

    # ── CPP2 ──
    w = max(ytd_pensionable, params.cpp_ympe * (pm / TWELVE))
    cpp2 = min(
        max(ZERO, params.cpp2_max * (pm / TWELVE) - ytd_cpp2),
        max(ZERO, (ytd_pensionable + pi - w) * params.cpp2_rate),
    )
    cpp2 = _round_cent(cpp2)

    # ── EI ──
    ei = _round_cent(min(max(ZERO, params.ei_max_premium - ytd_ei), params.ei_rate * ie))

    # ── F5A: additional CPP contributions deducted from taxable income ──
    if cpp_total == ZERO and cpp2 == ZERO:
        f5a = ZERO
    else:
        f5a = cpp_total * (params.cpp_first_addl_rate / params.cpp_total_rate) + cpp2

    # ── Step 1: annual taxable income A ──
    a = p * (gross - rpp - union_dues - f5a)
    if a < ZERO:
        total_tax = _round_cent(additional_tax)
        return Result(
            federal_tax=_round_cent(additional_tax),
            provincial_tax=ZERO,
            total_tax=total_tax,
            cpp_total=cpp_total,
            cpp2=cpp2,
            ei_premium=ei,
            total_deductions=_round_cent(total_tax + cpp_total + cpp2 + ei),
        )

    # Shared annualized-and-capped CPP-base and EI amounts for the K2/K2P credits.
    cpp_base_annual = min(p * cpp_base, params.cpp_max_base * (pm / TWELVE))
    ei_annual = min(p * ei, params.ei_max_premium)

    # ── Steps 2-3: federal tax ──
    fb = _bracket_for(a, params.fed_brackets)
    k1 = params.fed_k1[federal_claim_code]
    k2 = Decimal("0.14") * cpp_base_annual + Decimal("0.14") * ei_annual
    k4 = Decimal("0.14") * min(a, params.fed_cea)
    t3 = max(ZERO, fb.rate * a - fb.constant - k1 - k2 - k4)
    t1 = t3

    # ── Steps 4-5: Ontario tax ──
    ob = _bracket_for(a, params.on_brackets)
    k1p = params.on_k1p[provincial_claim_code]
    lowest_on_rate = params.on_brackets[0].rate
    k2p = lowest_on_rate * cpp_base_annual + lowest_on_rate * ei_annual
    t4 = max(ZERO, ob.rate * a - ob.constant - k1p - k2p)

    v1 = sum((rate * (t4 - thr) for thr, rate in params.on_surtax if t4 > thr), ZERO)
    v2 = _ontario_health_premium(a)
    combined = t4 + v1
    s = max(ZERO, min(combined, Decimal(2) * params.on_s2 - combined))
    t2 = max(ZERO, t4 + v1 + v2 - s)

    # ── Step 6: per-period tax ──
    total_tax = _round_cent((t1 + t2) / p + additional_tax)
    federal_tax = _round_cent(t1 / p)
    provincial_tax = _round_cent(t2 / p)
    total_deductions = _round_cent(total_tax + cpp_total + cpp2 + ei)

    return Result(
        federal_tax=federal_tax,
        provincial_tax=provincial_tax,
        total_tax=total_tax,
        cpp_total=cpp_total,
        cpp2=cpp2,
        ei_premium=ei,
        total_deductions=total_deductions,
    )
