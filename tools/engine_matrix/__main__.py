# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CLI runner for the combinatorial engine-matrix harness.

Run from the repo root with the CRA edition CSVs on disk::

    python -m tools.engine_matrix                       # ~2,700 cases, offline
    python -m tools.engine_matrix --scale full          # ~4,600 cases
    python -m tools.engine_matrix --pdoc                # + sampled live PDOC check
    python -m tools.engine_matrix --pdoc --refresh-golden

Exit code is the number of failing cases (0 = everything agreed / held).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

# Make ``payette`` (under src/) and the repo-root packages (``tests``, ``tools``)
# importable when run in place, without requiring an editable install.
_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))
sys.path.insert(0, str(_REPO_ROOT))

from tests.support.independent_t4127 import calculate_ontario, load_params  # noqa: E402

from payette.engine.editions import Edition  # noqa: E402
from payette.engine.interface import (  # noqa: E402
    SUPPORTED_PROVINCES,
    DeductionRequest,
    calculate,
)
from tools.engine_matrix.cases import CaseCaps, generate_cases  # noqa: E402
from tools.engine_matrix.invariants import CENT, ZERO, Caps, check_invariants  # noqa: E402

# Fields the Ontario independent oracle and the sampled PDOC check compare.
_ORACLE_FIELDS = (
    "federal_tax",
    "provincial_tax",
    "total_tax",
    "cpp_total",
    "cpp2",
    "ei_premium",
    "total_deductions",
)
_GOLDEN_PATH = Path(__file__).resolve().parent / "pdoc_golden.json"


def _resolve_data_dir(arg: str | None, edition_label: str) -> Path:
    """Resolve the edition's CRA CSV directory (``.../cra_data/<label>``)."""
    if arg:
        return Path(arg)
    env = os.environ.get("PAYETTE_TEST_CRA_DIR")
    if env:
        base = Path(env)
        return base if base.name == edition_label else base / edition_label
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Payette" / "cra_data" / edition_label
    raise SystemExit("No CRA data directory found; pass --data-dir <.../cra_data/2026-01>.")


def _edition_for(data_dir: Path) -> Edition:
    """Build the Edition metadata from a ``YYYY-MM`` directory name."""
    label = data_dir.name
    try:
        year, month = (int(part) for part in label.split("-"))
    except ValueError as exc:
        raise SystemExit(
            f"Edition dir name {label!r} is not YYYY-MM; pass --edition-label."
        ) from exc
    return Edition(id=1, label=label, effective_start=date(year, month, 1))


def _on_oracle_eligible(req: DeductionRequest) -> bool:
    """True if the Ontario independent oracle supports this request's inputs.

    The oracle covers the Ontario + federal path with claim codes, YTD, RPP, union
    dues, additional tax, and CPP months — but not bonuses, the prescribed-zone /
    authorized-deduction inputs, the Ontario dependant reduction, or pensionable/
    insurable overrides. Cases using those fall back to invariant checks only.
    """
    return (
        req.province == "ON"
        and req.bonus == ZERO
        and req.prescribed_zone == ZERO
        and req.annual_deductions == ZERO
        and req.on_dependants_children == 0
        and req.on_dependants_disabled == 0
        and req.pensionable_earnings is None
        and req.insurable_earnings is None
    )


def _describe(req: DeductionRequest) -> str:
    """A compact one-line label for a case."""
    return (
        f"{req.province} {req.pay_period}pp gross={req.gross_pay} "
        f"cc={req.federal_claim_code}/{req.provincial_claim_code}"
    )


def _run_matrix(
    cases: list[DeductionRequest], edition: Edition, data_dir: Path, params: object, inv_caps: Caps
) -> list[tuple[str, str]]:
    """Run every case through the boundary; return (kind, detail) for each failure."""
    failures: list[tuple[str, str]] = []
    root = data_dir.parent
    for req in cases:
        try:
            resp = calculate(req, edition, cra_data_dir=root)
        except Exception as exc:
            failures.append(("error", f"{_describe(req)}: {exc}"))
            continue

        problems = check_invariants(req, resp, inv_caps)
        if problems:
            failures.append(("invariant", f"{_describe(req)}: {'; '.join(problems)}"))

        if _on_oracle_eligible(req):
            indep = calculate_ontario(
                params,  # type: ignore[arg-type]
                gross=req.gross_pay,
                pay_period=req.pay_period,
                federal_claim_code=req.federal_claim_code,
                provincial_claim_code=req.provincial_claim_code,
                ytd_cpp=req.ytd_cpp,
                ytd_cpp2=req.ytd_cpp2,
                ytd_ei=req.ytd_ei,
                ytd_pensionable=req.ytd_pensionable,
                rpp=req.rpp_contributions,
                union_dues=req.union_dues,
                additional_tax=req.additional_tax,
                cpp_months=req.cpp_months,
            )
            diffs = [
                f"{f}: boundary={getattr(resp, f)} independent={getattr(indep, f)}"
                for f in _ORACLE_FIELDS
                if getattr(resp, f) != getattr(indep, f)
            ]
            if diffs:
                failures.append(("oracle", f"{_describe(req)}: {'; '.join(diffs)}"))
    return failures


def _run_monotonicity(edition: Edition, data_dir: Path) -> list[tuple[str, str]]:
    """Tax must not fall as gross rises (fixed province/period/claim). Report drops."""
    failures: list[tuple[str, str]] = []
    root = data_dir.parent
    grosses = [Decimal(g) for g in ("200", "500", "1000", "1500", "2000", "3000", "5000", "8000")]
    for province in SUPPORTED_PROVINCES:
        previous: Decimal | None = None
        for gross in grosses:
            resp = calculate(
                DeductionRequest(province=province, pay_period=26, gross_pay=gross),
                edition,
                cra_data_dir=root,
            )
            if previous is not None and resp.total_tax < previous - CENT:
                failures.append(
                    (
                        "monotonicity",
                        f"{province} 26pp: total_tax fell "
                        f"{previous}->{resp.total_tax} at gross {gross}",
                    )
                )
            previous = resp.total_tax
    return failures


def _run_determinism(
    cases: list[DeductionRequest], edition: Edition, data_dir: Path, sample: int
) -> list[tuple[str, str]]:
    """The same request twice must give an identical response."""
    failures: list[tuple[str, str]] = []
    root = data_dir.parent
    for req in cases[:sample]:
        first = calculate(req, edition, cra_data_dir=root)
        second = calculate(req, edition, cra_data_dir=root)
        if first != second:
            failures.append(("determinism", f"{_describe(req)}: two calls differ"))
    return failures


def _run_pdoc(
    edition: Edition, data_dir: Path, browser: str, refresh: bool
) -> tuple[int, list[tuple[str, str]]]:
    """Cross-check a representative sample against CRA PDOC, using a golden cache.

    Cached PDOC figures let ordinary runs compare offline; ``--refresh-golden``
    re-queries PDOC live (Selenium + a browser) and updates the cache.
    """
    from tools.pdoc_validate.pdoc_harness import DEFAULT_CASES, pay_date_for, query_pdoc

    golden: dict[str, dict[str, str]] = {}
    if _GOLDEN_PATH.exists():
        golden = json.loads(_GOLDEN_PATH.read_text(encoding="utf-8"))

    pdoc_keys = (
        "federal_tax",
        "provincial_tax",
        "total_tax",
        "cpp",
        "cpp2",
        "ei",
        "total_deductions",
    )
    field_map = list(zip(pdoc_keys, _ORACLE_FIELDS, strict=True))
    root = data_dir.parent
    failures: list[tuple[str, str]] = []
    checked = 0

    for case in DEFAULT_CASES:
        key = f"{edition.label}:{case.province}:{case.pay_period}:{case.gross}"
        cached = golden.get(key)
        if cached is None or refresh:
            try:
                result = query_pdoc(case, pay_date_for(edition.label), browser=browser)
            except Exception as exc:
                print(f"  PDOC query skipped for {key}: {exc}")
                continue
            cached = {k: str(getattr(result, k)) for k in pdoc_keys}
            golden[key] = cached

        resp = calculate(
            DeductionRequest(
                province=case.province, pay_period=case.pay_period, gross_pay=case.gross
            ),
            edition,
            cra_data_dir=root,
        )
        checked += 1
        diffs = [
            f"{pk}: PDOC={cached[pk]} boundary={getattr(resp, rk)}"
            for pk, rk in field_map
            if abs(getattr(resp, rk) - Decimal(cached[pk])) > CENT
        ]
        if diffs:
            failures.append(("pdoc", f"{key}: {'; '.join(diffs)}"))

    _GOLDEN_PATH.write_text(json.dumps(golden, indent=2, sort_keys=True), encoding="utf-8")
    return checked, failures


def main(argv: list[str] | None = None) -> int:
    """Run the engine matrix and print a summary; return the failure count."""
    # Quiet the per-calculation debug log so the summary is readable over thousands of cases.
    logging.getLogger("payette").setLevel(logging.WARNING)

    parser = argparse.ArgumentParser(description="Combinatorial engine validation (dev only).")
    parser.add_argument(
        "--data-dir", help="Edition CSV dir (default: the app-data cra_data folder)"
    )
    parser.add_argument("--edition-label", default="2026-01", help="Edition label (YYYY-MM)")
    parser.add_argument("--scale", choices=("base", "full"), default="base")
    parser.add_argument("--show", type=int, default=20, help="Max failure details to print")
    parser.add_argument("--pdoc", action="store_true", help="Also run the sampled PDOC check")
    parser.add_argument("--browser", choices=("chrome", "edge"), default="chrome")
    parser.add_argument("--refresh-golden", action="store_true", help="Re-query PDOC live")
    args = parser.parse_args(argv)

    data_dir = _resolve_data_dir(args.data_dir, args.edition_label)
    if not data_dir.is_dir():
        raise SystemExit(f"CRA data directory not found: {data_dir}")
    edition = _edition_for(data_dir)
    params = load_params(data_dir)

    case_caps = CaseCaps(
        ympe=params.cpp_ympe,
        cpp_max_total=params.cpp_max_total,
        cpp_max_base=params.cpp_max_base,
        ei_max_premium=params.ei_max_premium,
    )
    inv_caps = Caps(
        cpp_max_total=params.cpp_max_total,
        cpp2_max=params.cpp2_max,
        ei_max_premium=params.ei_max_premium,
    )

    cases = generate_cases(case_caps, scale=args.scale)
    print(f"Engine matrix: edition {edition.label}, {len(cases)} cases (scale={args.scale})")

    failures = _run_matrix(cases, edition, data_dir, params, inv_caps)
    failures += _run_monotonicity(edition, data_dir)
    failures += _run_determinism(cases, edition, data_dir, sample=100)

    oracle_checked = sum(1 for req in cases if _on_oracle_eligible(req))
    print(f"  offline cases      : {len(cases)}")
    print(f"  ON oracle compared : {oracle_checked}")

    if args.pdoc:
        checked, pdoc_failures = _run_pdoc(edition, data_dir, args.browser, args.refresh_golden)
        failures += pdoc_failures
        print(f"  PDOC sample checked: {checked}")

    by_kind: dict[str, int] = {}
    for kind, _detail in failures:
        by_kind[kind] = by_kind.get(kind, 0) + 1

    print("\n=== RESULT ===")
    if not failures:
        print(
            "All cases held: invariants, Ontario oracle, monotonicity, determinism"
            + (", PDOC" if args.pdoc else "")
            + " — 0 failures."
        )
        return 0

    summary = ", ".join(f"{k}={n}" for k, n in sorted(by_kind.items()))
    print(f"{len(failures)} failure(s): {summary}")
    for kind, detail in failures[: args.show]:
        print(f"  [{kind}] {detail}")
    if len(failures) > args.show:
        print(f"  ... and {len(failures) - args.show} more")
    return len(failures)


if __name__ == "__main__":
    raise SystemExit(main())
