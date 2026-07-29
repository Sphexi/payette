"""Penny-for-penny engine cross-check against real CRA data (network-marked).

Regression guard. Runs the boundary
(:func:`payette.engine.interface.calculate`) and the deliberately-independent
implementation in :mod:`tests.support.independent_t4127` over a matrix of pay
periods / claim codes / incomes (spanning the CPP/EI caps) and CPP2-activation
cases, and asserts they agree to the cent.

This test needs the real 2026-01 CRA CSVs, which are Crown copyright and never
committed, so it is marked ``network`` and **deselected by default** (see the
``addopts`` in ``pyproject.toml``). Run it explicitly::

    pytest -m network tests/test_engine_crosscheck.py

The CSVs are fetched once into a session-scoped cache (or taken from
``PAYETTE_TEST_CRA_DIR`` if that points at an existing ``.../2026-01`` directory).
"""

from __future__ import annotations

import os
import urllib.request
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.engine.editions import Edition
from payette.engine.interface import DeductionRequest, calculate
from tests.support.independent_t4127 import Params, calculate_ontario, load_params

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

_COMPARED_FIELDS = (
    "federal_tax",
    "provincial_tax",
    "total_tax",
    "cpp_total",
    "cpp2",
    "ei_premium",
    "total_deductions",
)


@pytest.fixture(scope="session")
def cra_2026_01_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a directory holding the 21 real 2026-01 CRA CSVs.

    Uses ``PAYETTE_TEST_CRA_DIR/2026-01`` if it already has the CSVs; otherwise
    downloads them once from canada.ca into a session-scoped temp directory.
    """
    override = os.environ.get("PAYETTE_TEST_CRA_DIR")
    if override:
        candidate = Path(override)
        if candidate.name != "2026-01":
            candidate = candidate / "2026-01"
        if (candidate / "ei-01-26e.csv").is_file():
            return candidate

    target = tmp_path_factory.mktemp("cra_data") / "2026-01"
    target.mkdir()
    for name in _CSV_NAMES:
        try:
            with urllib.request.urlopen(f"{_BASE}/{name}", timeout=30) as resp:
                (target / name).write_bytes(resp.read())
        except Exception as exc:
            pytest.skip(f"could not download CRA CSV {name}: {exc}")
    return target


@pytest.fixture(scope="session")
def params(cra_2026_01_dir: Path) -> Params:
    """The independently-parsed 2026 CRA parameters."""
    return load_params(cra_2026_01_dir)


@pytest.fixture
def edition() -> Edition:
    """The 2026-01 edition metadata (no DB needed for calculation)."""
    return Edition(id=1, label="2026-01", effective_start=date(2026, 1, 1))


def _matrix() -> list[tuple[int, str, int, int]]:
    cases: list[tuple[int, str, int, int]] = []
    for pay_period in (52, 26, 24, 12):
        for gross in ("500", "1000", "1500", "2500", "5000", "10000"):
            for fcc, pcc in ((1, 1), (0, 0), (3, 2)):
                cases.append((pay_period, gross, fcc, pcc))
    return cases


@pytest.mark.parametrize(("pay_period", "gross", "fcc", "pcc"), _matrix())
def test_ontario_matches_independent(
    params: Params,
    edition: Edition,
    cra_2026_01_dir: Path,
    pay_period: int,
    gross: str,
    fcc: int,
    pcc: int,
) -> None:
    """Ontario deductions match the independent implementation, to the cent."""
    gross_dec = Decimal(gross)
    resp = calculate(
        DeductionRequest(
            province="ON",
            pay_period=pay_period,
            gross_pay=gross_dec,
            federal_claim_code=fcc,
            provincial_claim_code=pcc,
        ),
        edition,
        cra_data_dir=cra_2026_01_dir.parent,
    )
    indep = calculate_ontario(
        params,
        gross=gross_dec,
        pay_period=pay_period,
        federal_claim_code=fcc,
        provincial_claim_code=pcc,
    )
    for field in _COMPARED_FIELDS:
        assert getattr(resp, field) == getattr(indep, field), (
            f"{field} differs at ON {pay_period}pp ${gross} cc{fcc}/{pcc}: "
            f"boundary={getattr(resp, field)} independent={getattr(indep, field)}"
        )


@pytest.mark.parametrize(
    ("gross", "pay_period", "fcc", "pcc"),
    [
        ("16000", 12, 1, 1),  # A ≈ 192k — low band, claim code 1 (operator case)
        ("18500", 12, 1, 1),  # A ≈ 222k — mid band
        ("9000", 24, 1, 1),  # A ≈ 216k — mid band, semi-monthly
        ("18500", 12, 3, 2),  # mid band, higher claim codes
        ("22000", 12, 1, 1),  # A ≈ 264k — above the band end
    ],
)
def test_high_income_bpaf_band_matches_independent(
    params: Params,
    edition: Edition,
    cra_2026_01_dir: Path,
    gross: str,
    pay_period: int,
    fcc: int,
    pcc: int,
) -> None:
    """High-income (would-be BPAF-clawback band) deductions match the independent impl.

    The engine uses the *maximum* BPAF and never applies the
    high-income BPAF clawback. This was validated against CRA
    PDOC and confirmed to be **correct for source deductions**: PDOC does
    not taper the basic personal amount in the payroll withholding calculation (the
    reduction reconciles on the T1 return). See ``vendor/PROVENANCE.md`` and
    ``documentation/engine-validation.md``. These cases pin that behaviour — the
    boundary and the independent implementation agree penny-for-penny above the
    ~$181,440 threshold, both using the maximum BPAF, with CPP/EI fully capped and
    income in the top federal bracket.
    """
    gross_dec = Decimal(gross)
    resp = calculate(
        DeductionRequest(
            province="ON",
            pay_period=pay_period,
            gross_pay=gross_dec,
            federal_claim_code=fcc,
            provincial_claim_code=pcc,
        ),
        edition,
        cra_data_dir=cra_2026_01_dir.parent,
    )
    indep = calculate_ontario(
        params,
        gross=gross_dec,
        pay_period=pay_period,
        federal_claim_code=fcc,
        provincial_claim_code=pcc,
    )
    assert resp.annual_taxable_income > Decimal("181440"), (
        "test case must land above the BPAF clawback start to pin high-income behaviour"
    )
    for field in _COMPARED_FIELDS:
        assert getattr(resp, field) == getattr(indep, field), (
            f"{field} differs at ON {pay_period}pp ${gross} cc{fcc}/{pcc}: "
            f"boundary={getattr(resp, field)} independent={getattr(indep, field)}"
        )


@pytest.mark.parametrize(
    ("gross", "pay_period", "ytd_pensionable", "ytd_cpp2"),
    [
        ("4000", 26, "76000", "0"),
        ("6000", 12, "80000", "100"),
        ("3000", 52, "84000", "0"),
    ],
)
def test_cpp2_activation_matches_independent(
    params: Params,
    edition: Edition,
    cra_2026_01_dir: Path,
    gross: str,
    pay_period: int,
    ytd_pensionable: str,
    ytd_cpp2: str,
) -> None:
    """CPP2 (activated once YTD pensionable exceeds the YMPE) matches, to the cent."""
    gross_dec = Decimal(gross)
    resp = calculate(
        DeductionRequest(
            province="ON",
            pay_period=pay_period,
            gross_pay=gross_dec,
            ytd_pensionable=Decimal(ytd_pensionable),
            ytd_cpp2=Decimal(ytd_cpp2),
        ),
        edition,
        cra_data_dir=cra_2026_01_dir.parent,
    )
    indep = calculate_ontario(
        params,
        gross=gross_dec,
        pay_period=pay_period,
        ytd_pensionable=Decimal(ytd_pensionable),
        ytd_cpp2=Decimal(ytd_cpp2),
    )
    assert resp.cpp2 > Decimal("0"), "expected CPP2 to be active in this case"
    for field in _COMPARED_FIELDS:
        assert getattr(resp, field) == getattr(indep, field), f"{field} differs"


@pytest.mark.parametrize(
    ("gross", "pay_period", "ytd_ei", "ytd_cpp"),
    [
        ("2000", 26, "1100.00", "4200.00"),
        ("3000", 52, "1123.07", "4230.45"),
    ],
)
def test_ytd_caps_match_independent(
    params: Params,
    edition: Edition,
    cra_2026_01_dir: Path,
    gross: str,
    pay_period: int,
    ytd_ei: str,
    ytd_cpp: str,
) -> None:
    """CPP/EI annual-cap clamping (via YTD) matches the independent impl, to the cent."""
    gross_dec = Decimal(gross)
    resp = calculate(
        DeductionRequest(
            province="ON",
            pay_period=pay_period,
            gross_pay=gross_dec,
            ytd_ei=Decimal(ytd_ei),
            ytd_cpp=Decimal(ytd_cpp),
        ),
        edition,
        cra_data_dir=cra_2026_01_dir.parent,
    )
    indep = calculate_ontario(
        params,
        gross=gross_dec,
        pay_period=pay_period,
        ytd_ei=Decimal(ytd_ei),
        ytd_cpp=Decimal(ytd_cpp),
    )
    for field in _COMPARED_FIELDS:
        assert getattr(resp, field) == getattr(indep, field), f"{field} differs"
