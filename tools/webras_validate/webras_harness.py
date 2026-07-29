"""WebRAS/WinRAS cross-check harness — DEV/VALIDATION ONLY, never in payette.exe.

The Quebec analogue of :mod:`tools.pdoc_validate.pdoc_harness`. It drives Revenu
Québec's **WebRAS** ("Calculation of Source Deductions and Employer Contributions")
web tool and compares its per-period figures — Quebec income tax, QPP, QPP2, QPIP,
and (for the federal side) EI and federal tax — penny-for-penny against Payette's
calculation boundary (:func:`payette.engine.interface.calculate`) for a Quebec
(``QC``) employee. WebRAS is Revenu Québec's own calculator and, like CRA PDOC,
has **no API**, so this scrapes the interactive web form.

Why this is a *scaffold*, not a CI test
---------------------------------------
* **WebRAS is interactive-only** (finding #I): there is no machine-readable RQ
  parameter feed and no automatable API. Driving it needs Selenium + a browser and
  tolerates neither headless CI nor the offline test environment — exactly like the
  CRA PDOC harness, which is also a manual, dev-only oracle.
* The engine's *unit* correctness is covered offline by
  ``tests/test_quebec_engine.py``, which reproduces the **worked examples printed
  in Revenu Québec guide TP-1015.F-V** (Appendix 1 income tax, Appendix 3 QPP)
  penny-for-penny — those printed examples are themselves an authoritative RQ
  oracle. This harness is the *live* cross-check the operator/developer
  runs against WebRAS when validating a new Revenu Québec edition.

**This tool is never shipped.** It lives under ``tools/`` (excluded from the
PyInstaller build) and imports the Payette **boundary** only — never the Quebec
engine internals — so it validates exactly what the application computes.

Usage (from the repo root, with the CRA CSVs for the edition downloaded)::

    python -m tools.webras_validate.webras_harness --data-dir <cra_data>/2026-01 \\
        --case QC:26:4000

Requires ``pip install selenium`` and Chrome or Edge, plus a manual pass through
any WebRAS session/consent prompts. Alternatively, Revenu Québec's downloadable
**WinRAS** desktop program can be used as the oracle by hand for the same cases.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

WEBRAS_URL = "https://www.revenuquebec.ca/en/online-services/tools/webras/"

# A penny of tolerance to absorb presentation rounding, as in the PDOC harness.
_TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class QuebecCase:
    """One WebRAS validation case for a Quebec employee (claim/deduction default)."""

    pay_period: int
    gross_pay: Decimal
    federal_claim_code: int = 1
    e_personal_amount: Decimal | None = None


def _parse_case(spec: str) -> QuebecCase:
    """Parse a ``QC:<pay_period>:<gross>`` case spec (province is always QC)."""
    parts = spec.split(":")
    if len(parts) != 3 or parts[0].upper() != "QC":
        raise ValueError(f"case must be 'QC:<pay_period>:<gross>', got {spec!r}")
    return QuebecCase(pay_period=int(parts[1]), gross_pay=Decimal(parts[2]))


def _payette_figures(case: QuebecCase, data_dir: Path) -> dict[str, Decimal]:
    """Compute Payette's per-period figures for ``case`` through the boundary.

    Imports the boundary lazily so this module can be inspected without the engine
    configured. Returns the fields WebRAS reports, for the side-by-side table.
    """
    from payette.engine.editions import Edition
    from payette.engine.interface import QUEBEC, DeductionRequest, calculate

    req = DeductionRequest(
        province=QUEBEC,
        pay_period=case.pay_period,
        gross_pay=case.gross_pay,
        federal_claim_code=case.federal_claim_code,
    )
    edition = Edition(id=1, label=data_dir.name, effective_start=date(2026, 1, 1))
    resp = calculate(req, edition, cra_data_dir=data_dir.parent)
    return {
        "federal_tax": resp.federal_tax,
        "quebec_tax": resp.provincial_tax,
        "qpp": resp.cpp_total,
        "qpp2": resp.cpp2,
        "ei": resp.ei_premium,
        "qpip": resp.qpip_premium,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Prints the Payette figures and the WebRAS comparison plan.

    The actual Selenium form-driving is intentionally left as a documented manual
    step (WebRAS gates automated access); this entry point computes and prints
    Payette's side so a developer can key the same case into WebRAS/WinRAS and
    compare. Returns a process exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True, help="CRA edition data dir")
    parser.add_argument("--case", action="append", default=["QC:26:4000"], help="QC:pp:gross")
    args = parser.parse_args(argv)

    print(f"WebRAS oracle: {WEBRAS_URL}")
    print("Enter each case into WebRAS/WinRAS by hand and compare to Payette below.\n")
    for spec in args.case:
        case = _parse_case(spec)
        figures = _payette_figures(case, args.data_dir)
        print(f"Case {spec} (Payette):")
        for name, value in figures.items():
            print(f"  {name:>12}: {value}")
        print()
    return 0


if __name__ == "__main__":  # pragma: no cover - manual dev tool
    raise SystemExit(main())
