"""Offline unit tests for the calculation boundary (``payette.engine.interface``).

These test the boundary's *own* responsibilities — request validation, the
wrap+guard rounding correction, per-edition CRA-data caching, missing-data
handling, and the vendor-isolation invariant — without any network access
or real (Crown-copyright) CRA data. The vendored engine's numeric correctness is
covered separately by the penny-for-penny ``tests/test_engine_crosscheck.py``
(marked ``network``) and the PDOC harness under ``tools/``.

The formula path is stubbed via monkeypatch so these run fast and deterministically
in CI.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from payette.engine import interface
from payette.engine.editions import Edition, clear_edition_cache
from payette.engine.interface import (
    QUEBEC,
    SUPPORTED_PAY_PERIODS,
    SUPPORTED_PROVINCES,
    DeductionRequest,
    EditionDataMissingError,
    calculate,
    clear_cra_cache,
)
from payette.engine.tax_config import default_formula_constants
from payette.engine.vendor.payroll_calc.data.schema import CraData, JurisdictionParams, TaxBracket


def _bundle() -> interface._EditionBundle:
    """A minimal resolved-edition bundle for the non-QC boundary tests.

    Carries just enough ``cra`` (a federal bracket so the lowest-rate ``R1`` resolves)
    plus the cited default residue; the vendored calculation itself is stubbed, so the
    rest of the ``cra`` data is unused.
    """
    cra = CraData(
        federal=JurisdictionParams(
            brackets=[
                TaxBracket(threshold=Decimal("0"), rate=Decimal("0.14"), constant=Decimal("0"))
            ]
        )
    )
    return interface._EditionBundle(
        cra=cra, constants=default_formula_constants("2026-01"), quebec=None
    )


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    """Ensure each test starts with an empty parsed-CRA-data cache."""
    clear_cra_cache()


@pytest.fixture
def edition() -> Edition:
    return Edition(id=1, label="2026-01", effective_start=date(2026, 1, 1))


def _vendor_response(**overrides: Decimal | None) -> SimpleNamespace:
    """A stand-in for the vendored ``DeductionResponse`` with sensible defaults."""
    base: dict[str, Decimal | None] = {
        "federal_tax": Decimal("100.00"),
        "provincial_tax": Decimal("50.00"),
        "total_tax": Decimal("150.00"),
        "cpp_total": Decimal("55.50"),
        "cpp_base_portion": Decimal("46.17"),
        "cpp2": Decimal("0.00"),
        "ei_premium": Decimal("16.30"),
        "total_deductions": Decimal("221.80"),
        "bonus_tax": None,
        "annual_taxable_income": Decimal("50000.00"),
        "basic_federal_tax": Decimal("5000.00"),
        "annual_federal_tax": Decimal("5000.00"),
        "basic_provincial_tax": Decimal("2500.00"),
        "annual_provincial_tax": Decimal("2500.00"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


# ── Request validation ────────────────────────────────────────────────────────


def test_all_supported_provinces_accepted() -> None:
    for prov in SUPPORTED_PROVINCES:
        req = DeductionRequest(province=prov, pay_period=52, gross_pay=Decimal("1000"))
        assert req.province == prov


def test_province_is_normalised_to_upper() -> None:
    assert DeductionRequest(province="on", pay_period=52, gross_pay=Decimal("1")).province == "ON"


def test_quebec_is_accepted_by_request() -> None:
    """QC is now an enabled jurisdiction: the request constructs fine.

    The Quebec-engine gate is enforced at :func:`calculate`, not in request
    validation, so a QC request can be built and stored before the Quebec engine
    exists.
    """
    assert QUEBEC in SUPPORTED_PROVINCES
    req = DeductionRequest(province="QC", pay_period=52, gross_pay=Decimal("1000"))
    assert req.province == "QC"


def test_quebec_calculate_never_hits_the_vendor_core(
    monkeypatch: pytest.MonkeyPatch, edition: Edition
) -> None:
    """A QC calculation is dispatched to the Quebec engine, never the T4127 core.

    The Quebec engine computes QC; the vendored ``_vendor_calculate`` must
    not be called for a QC request — QC never routes through T4127. The
    Quebec dispatch itself is exercised end-to-end in ``tests/test_quebec_engine.py``.
    """
    sentinel = _vendor_response()  # any DeductionResponse-shaped object
    called = {"vendor": False}
    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _bundle())
    monkeypatch.setattr(
        interface, "_vendor_calculate", lambda *_a, **_k: called.__setitem__("vendor", True)
    )
    monkeypatch.setattr(interface, "_calculate_quebec", lambda *_a, **_k: sentinel)

    result = calculate(
        DeductionRequest(province="QC", pay_period=52, gross_pay=Decimal("1000")),
        edition,
        cra_data_dir=Path("unused"),
    )
    assert result is sentinel
    assert called == {"vendor": False}


def test_unknown_province_is_rejected() -> None:
    with pytest.raises(ValidationError):
        DeductionRequest(province="ZZ", pay_period=52, gross_pay=Decimal("1000"))


@pytest.mark.parametrize("period", SUPPORTED_PAY_PERIODS)
def test_supported_pay_periods_accepted(period: int) -> None:
    assert DeductionRequest(province="ON", pay_period=period, gross_pay=Decimal("1")).pay_period


def test_unsupported_pay_period_rejected() -> None:
    with pytest.raises(ValidationError, match="Unsupported pay period"):
        DeductionRequest(province="ON", pay_period=13, gross_pay=Decimal("1000"))


def test_claim_code_bounds_enforced() -> None:
    with pytest.raises(ValidationError):
        DeductionRequest(
            province="ON", pay_period=52, gross_pay=Decimal("1"), federal_claim_code=11
        )


def test_request_is_frozen() -> None:
    req = DeductionRequest(province="ON", pay_period=52, gross_pay=Decimal("1000"))
    with pytest.raises(ValidationError):
        req.gross_pay = Decimal("2000")  # type: ignore[misc]


# ── wrap+guard: bonus rounding and total re-derivation ────────────────────────


def test_bonus_tax_is_rounded_and_total_rederived(
    monkeypatch: pytest.MonkeyPatch, edition: Edition
) -> None:
    """The unrounded vendor ``bonus_tax`` is rounded and the total is re-summed."""
    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _bundle())
    vendor_resp = _vendor_response(
        total_tax=Decimal("150.00"),
        cpp_total=Decimal("55.50"),
        cpp2=Decimal("0.00"),
        ei_premium=Decimal("16.30"),
        bonus_tax=Decimal("293.694661512605042016806719"),  # raw, unrounded
        total_deductions=Decimal("515.49"),  # vendor's own (uses unrounded bonus)
    )
    monkeypatch.setattr(interface, "_vendor_calculate", lambda *_a, **_k: vendor_resp)

    resp = calculate(
        DeductionRequest(
            province="ON", pay_period=26, gross_pay=Decimal("2500"), bonus=Decimal("1000")
        ),
        edition,
        cra_data_dir=Path("unused"),
    )

    assert resp.bonus_tax == Decimal("293.69")
    # total = tax + cpp + cpp2 + ei + rounded bonus, all cents
    assert resp.total_deductions == Decimal("515.49")
    assert resp.total_deductions == (
        resp.total_tax + resp.cpp_total + resp.cpp2 + resp.ei_premium + resp.bonus_tax
    )


def test_no_bonus_total_matches_components(
    monkeypatch: pytest.MonkeyPatch, edition: Edition
) -> None:
    """Without a bonus the guard is a no-op: total equals the summed components."""
    monkeypatch.setattr(interface, "_load_edition_bundle", lambda *_a, **_k: _bundle())
    vendor_resp = _vendor_response(
        total_tax=Decimal("150.00"),
        cpp_total=Decimal("55.50"),
        cpp2=Decimal("0.00"),
        ei_premium=Decimal("16.30"),
        bonus_tax=None,
        total_deductions=Decimal("221.80"),
    )
    monkeypatch.setattr(interface, "_vendor_calculate", lambda *_a, **_k: vendor_resp)

    resp = calculate(
        DeductionRequest(province="ON", pay_period=52, gross_pay=Decimal("1000")),
        edition,
        cra_data_dir=Path("unused"),
    )
    assert resp.bonus_tax is None
    assert resp.total_deductions == Decimal("221.80")
    assert resp.total_deductions == (resp.total_tax + resp.cpp_total + resp.cpp2 + resp.ei_premium)


# ── Per-edition CRA-data caching ──────────────────────────────────────────────


def test_edition_data_is_parsed_once_and_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, edition: Edition
) -> None:
    """``_load_cra_data`` runs once per edition, regardless of how many calls."""
    (tmp_path / edition.label).mkdir()
    calls = {"n": 0}

    def fake_loader(_dir: Path) -> object:
        calls["n"] += 1
        return object()

    monkeypatch.setattr(interface, "_load_cra_data", fake_loader)

    first = interface._load_edition_bundle(edition, tmp_path)
    second = interface._load_edition_bundle(edition, tmp_path)
    assert first is second
    assert calls["n"] == 1

    clear_cra_cache()
    interface._load_edition_bundle(edition, tmp_path)
    assert calls["n"] == 2


def test_different_editions_are_cached_separately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "2026-01").mkdir()
    (tmp_path / "2026-07").mkdir()
    calls = {"n": 0}
    monkeypatch.setattr(
        interface,
        "_load_cra_data",
        lambda _d: (calls.__setitem__("n", calls["n"] + 1), object())[1],
    )

    jan = Edition(id=1, label="2026-01", effective_start=date(2026, 1, 1))
    jul = Edition(id=2, label="2026-07", effective_start=date(2026, 7, 1))
    interface._load_edition_bundle(jan, tmp_path)
    interface._load_edition_bundle(jul, tmp_path)
    assert calls["n"] == 2


def test_registering_an_edition_reloads_its_cached_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "2026-07").mkdir()
    calls = {"n": 0}
    monkeypatch.setattr(
        interface,
        "_load_cra_data",
        lambda _d: (calls.__setitem__("n", calls["n"] + 1), object())[1],
    )
    jul = Edition(id=1, label="2026-07", effective_start=date(2026, 7, 1))
    interface._load_edition_bundle(jul, tmp_path)

    clear_edition_cache()
    interface._load_edition_bundle(jul, tmp_path)

    assert calls["n"] == 2


def test_missing_edition_data_raises(tmp_path: Path, edition: Edition) -> None:
    with pytest.raises(EditionDataMissingError, match="not found"):
        interface._load_edition_bundle(edition, tmp_path / "does-not-exist")


# ── Vendor isolation ──────────────────────────────────────────────────────────


def test_no_module_outside_engine_imports_vendor() -> None:
    """No module outside ``payette.engine`` may import the vendored engine."""
    src_root = Path(interface.__file__).resolve().parents[2]  # .../src
    package_root = src_root / "payette"
    engine_dir = package_root / "engine"

    offenders: list[str] = []
    for path in package_root.rglob("*.py"):
        if engine_dir in path.parents or path.parent == engine_dir:
            continue  # modules inside engine/ may import the vendor
        text = path.read_text(encoding="utf-8")
        if "engine.vendor" in text or "engine/vendor" in text:
            offenders.append(str(path.relative_to(src_root)))

    assert not offenders, f"modules outside engine/ import the vendored engine: {offenders}"
