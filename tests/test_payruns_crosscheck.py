"""End-to-end money-path cross-check for the native pay-run service (network).

Money-path rigor: drives the *whole* stack — the pay-run
service, the real calculation boundary, and SQLite storage — across a full year
of bi-weekly runs for a high earner, and asserts the annual CPP/EI caps actually
take effect (contributions taper to zero once the cap is reached), plus a
penny-for-penny check of the first period against the deliberately independent
implementation in :mod:`tests.support.independent_t4127`.

This complements — and does not replace — the engine cross-check
(``tests/test_engine_crosscheck.py``), which stays as the per-period penny
regression guard across provinces/claim-codes/frequencies. Both need the real
2026-01 CRA CSVs (Crown copyright, never committed), so this is ``network`` and
deselected by default. Run it explicitly::

    pytest -m network tests/test_payruns_crosscheck.py
"""

from __future__ import annotations

import os
import urllib.request
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import pytest

from payette.config import get_settings
from payette.engine.editions import register_edition
from payette.models import Employee
from payette.services import create_employee, create_native_draft, finalize_run, get_lines
from tests.support.independent_t4127 import calculate_ontario, load_params

pytestmark = pytest.mark.network

_BASE = "https://www.canada.ca/content/dam/cra-arc/formspubs/pub/t4127-jan"
_PROV = ("fd", "ab", "bc", "mb", "nb", "nl", "ns", "nt", "nv", "on", "pei", "sk", "yt")
_CSV_NAMES = [f"cc-{p}-01-26e.csv" for p in _PROV] + [
    "cpp-qpp-br-01-26e.csv",
    "cpp-qpp-ttl-01-26e.csv",
    "cpp-qpp-addntl-01-26e.csv",
    "cpp-qpp-scnd-addntl-01-26e.csv",
    "ei-01-26e.csv",
    "qpip-01-26e.csv",
    "rtsncmtrshldcnstnt-01-26e.csv",
    "thrrtsmnts-01-26e.csv",
]


@pytest.fixture
def cra_data_under_settings(initialized_db: Path) -> Path:
    """Place the real 2026-01 CRA CSVs under the isolated settings CRA dir.

    The service resolves CRA data from ``get_settings().cra_data_dir`` (no
    per-call override), so the edition's CSVs must live at
    ``<cra_data_dir>/2026-01/``. Uses ``PAYETTE_TEST_CRA_DIR`` if it already holds
    the CSVs; otherwise downloads them once from canada.ca.
    """
    target = get_settings().cra_data_dir / "2026-01"
    target.mkdir(parents=True, exist_ok=True)

    override = os.environ.get("PAYETTE_TEST_CRA_DIR")
    source_dir: Path | None = None
    if override:
        candidate = Path(override)
        if candidate.name != "2026-01":
            candidate = candidate / "2026-01"
        if (candidate / "ei-01-26e.csv").is_file():
            source_dir = candidate

    for name in _CSV_NAMES:
        dest = target / name
        if dest.is_file():
            continue
        if source_dir is not None:
            dest.write_bytes((source_dir / name).read_bytes())
            continue
        try:
            with urllib.request.urlopen(f"{_BASE}/{name}", timeout=30) as resp:
                dest.write_bytes(resp.read())
        except Exception as exc:  # pragma: no cover - network dependent
            pytest.skip(f"could not obtain CRA CSV {name}: {exc}")
    return target


def _employee(**overrides: object) -> Employee:
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Sam",
        "last_name": "Highearner",
        "sin": "046454286",
        "date_of_birth": date(1985, 5, 5),
        "province_of_employment": "ON",
        "pay_period": 26,
        "pay_rate": Decimal("4000.00"),  # ~$104k/yr → CPP & EI cap mid-year
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


def test_first_period_matches_independent(
    initialized_db: Path, cra_data_under_settings: Path
) -> None:
    """The first native line agrees penny-for-penny with the independent impl."""
    register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)
    create_employee(_employee(), db_path=initialized_db)

    run = create_native_draft(
        pay_date=date(2026, 1, 9),
        period_start=date(2025, 12, 27),
        period_end=date(2026, 1, 9),
        pay_period=26,
        db_path=initialized_db,
    ).run
    line = get_lines(run.id, db_path=initialized_db)[0]

    params = load_params(cra_data_under_settings)
    indep = calculate_ontario(params, gross=Decimal("4000.00"), pay_period=26)

    assert line.cpp == indep.cpp_total
    assert line.cpp2 == indep.cpp2
    assert line.ei == indep.ei_premium
    # federal + provincial store the exact total income tax withheld.
    assert line.total_income_tax == indep.total_tax


def test_cpp_and_ei_cap_over_the_year(initialized_db: Path, cra_data_under_settings: Path) -> None:
    """CPP and EI taper to zero once the annual caps are reached (YTD applied)."""
    register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)
    create_employee(_employee(), db_path=initialized_db)

    cpp_by_period: list[Decimal] = []
    ei_by_period: list[Decimal] = []

    pay_date = date(2026, 1, 9)
    for _ in range(26):
        run = create_native_draft(
            pay_date=pay_date,
            period_start=pay_date - timedelta(days=13),
            period_end=pay_date,
            pay_period=26,
            db_path=initialized_db,
        ).run
        finalize_run(run.id, db_path=initialized_db)
        line = get_lines(run.id, db_path=initialized_db)[0]
        cpp_by_period.append(line.cpp)
        ei_by_period.append(line.ei)
        pay_date += timedelta(days=14)

    # Starts contributing, and the final period is fully capped at zero.
    assert cpp_by_period[0] > Decimal("0")
    assert ei_by_period[0] > Decimal("0")
    assert cpp_by_period[-1] == Decimal("0")
    assert ei_by_period[-1] == Decimal("0")

    # Each is non-increasing across the year (a cap tapers, never rises).
    assert all(b <= a for a, b in pairwise(cpp_by_period))
    assert all(b <= a for a, b in pairwise(ei_by_period))
