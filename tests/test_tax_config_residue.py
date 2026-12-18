"""Residue threading (config → engine) fidelity + completeness tests.

Network-free proof that the PDF-transcribed residue is read from the resolved
edition config and honoured by the calculation:

* the cited **defaults** equal the pre-refactor in-code literals (so the threaded
  config path stays penny-for-penny — no drift);
* **editing** a residue value changes the calculation as predicted (closing the
  fidelity gap — a future-year config recalculates faithfully); and
* a config **missing** a consumed residue value is flagged by
  :func:`validate_config_completeness` and *raises* when its bundle is loaded, rather
  than silently defaulting.

The authoritative penny-for-penny gate against CRA PDOC / Revenu Québec WebRAS stays
the network-marked ``tests/test_engine_crosscheck.py`` / the ``tools/`` oracles; these
tests run offline on synthetic fixtures (no Crown-copyright data).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.engine import interface, tax_config
from payette.engine.editions import Edition
from payette.engine.interface import (
    DeductionRequest,
    calculate,
    employer_ei_multiplier,
)
from payette.engine.tax_config import (
    TAX_CONFIG_FILENAME,
    TaxConfig,
    assemble_tax_config,
    default_formula_constants,
    formula_constants_from_config,
    quebec_params_from_config,
    validate_config_completeness,
    write_tax_config,
)
from payette.engine.vendor.payroll_calc.data.schema import (
    ClaimCode,
    CppParams,
    CraData,
    EiParams,
    JurisdictionParams,
    QpipParams,
    TaxBracket,
    V1Tier,
)
from payette.engine.vendor.payroll_calc.formulas.credits import (
    calc_k4p_yukon,
    calc_k5p_alberta,
)
from payette.engine.vendor.payroll_calc.formulas.province_specific import bc_s, ontario_v2

_EFFECTIVE = date(2026, 1, 1)
ZERO = Decimal("0")


def _on_cra() -> CraData:
    """A complete-enough Ontario CraData for an end-to-end ``calculate``."""
    return CraData(
        federal=JurisdictionParams(
            brackets=[
                TaxBracket(threshold=Decimal("0"), rate=Decimal("0.14"), constant=Decimal("0")),
                TaxBracket(
                    threshold=Decimal("57375"), rate=Decimal("0.205"), constant=Decimal("3466")
                ),
            ],
            cea=Decimal("1500"),
        ),
        provinces={
            "ON": JurisdictionParams(
                brackets=[
                    TaxBracket(
                        threshold=Decimal("0"), rate=Decimal("0.0505"), constant=Decimal("0")
                    )
                ],
                s2=Decimal("12747"),
                v1_tiers=[
                    V1Tier(threshold=Decimal("5818"), rate=Decimal("0.20")),
                    V1Tier(threshold=Decimal("7446"), rate=Decimal("0.36")),
                ],
            )
        },
        federal_claim_codes=[
            ClaimCode(
                code=1,
                tc_from=None,
                tc_to=Decimal("16452"),
                tc=Decimal("16452"),
                k1=Decimal("2303.28"),
            )
        ],
        provincial_claim_codes={
            "ON": [
                ClaimCode(
                    code=1,
                    tc_from=None,
                    tc_to=Decimal("12747"),
                    tc=Decimal("12747"),
                    k1=Decimal("643.72"),
                )
            ]
        },
        cpp=CppParams(
            ympe=Decimal("74600"),
            basic_exemption=Decimal("3500"),
            ymce=Decimal("71100"),
            total_rate=Decimal("0.1190"),
            max_total=Decimal("8459.90"),
            base_rate=Decimal("0.0950"),
            max_base=Decimal("6753.60"),
            first_additional_rate=Decimal("0.0100"),
            max_first_additional=Decimal("711.00"),
            yampe=Decimal("85000"),
            second_additional_rate=Decimal("0.04"),
            max_second_additional=Decimal("416.00"),
        ),
        ei=EiParams(
            max_insurable=Decimal("68500"),
            employee_rate=Decimal("0.0163"),
            employer_rate=Decimal("0.02282"),
            max_employee_premium=Decimal("1116.55"),
            max_employer_premium=Decimal("1563.17"),
        ),
        qpip=QpipParams(
            max_insurable=Decimal("103000"),
            employee_rate=Decimal("0.00430"),
            employer_rate=Decimal("0.00602"),
            max_employee_premium=Decimal("442.90"),
            max_employer_premium=Decimal("620.06"),
        ),
    )


def _write_edition(tmp_path: Path, cra: CraData, *, formula_overrides: dict | None = None) -> Path:
    """Write an edition ``tax_config.json`` (optionally mutating residue); return the root."""
    edition_dir = tmp_path / "2026-01"
    edition_dir.mkdir(parents=True, exist_ok=True)
    config = assemble_tax_config(cra, label="2026-01", effective_start=_EFFECTIVE)
    if formula_overrides is not None:
        fc = dict(config.formula_constants)
        fc.update(formula_overrides)
        config = config.model_copy(update={"formula_constants": fc})
    write_tax_config(config, edition_dir / TAX_CONFIG_FILENAME)
    return tmp_path


def _calc_on(root: Path, gross: Decimal = Decimal("2500")) -> interface.DeductionResponse:
    interface.clear_cra_cache()
    edition = Edition(id=1, label="2026-01", effective_start=_EFFECTIVE)
    try:
        return calculate(
            DeductionRequest(province="ON", pay_period=26, gross_pay=gross),
            edition,
            cra_data_dir=root,
        )
    finally:
        interface.clear_cra_cache()


# ── No-drift: the cited defaults equal the pre-refactor literals ────────────────


def test_default_residue_locks_pre_refactor_2026_values() -> None:
    """The threaded defaults equal the deleted in-code literals (penny-for-penny)."""
    fc = default_formula_constants("2026-01")
    assert fc.bc_reduction_low == Decimal("25570")
    assert fc.bc_reduction_high == Decimal("41722")
    assert fc.bc_reduction_rate == Decimal("0.0356")
    assert fc.alberta_k5p_threshold == Decimal("4896")
    assert fc.alberta_k5p_rate == Decimal("0.25")
    assert fc.yukon_k4p_rate == Decimal("0.064")
    assert fc.ontario_tax_reduction_per_dependant == Decimal("554")
    assert fc.employer_ei_multiplier == Decimal("1.4")
    # Ontario Health Premium: the pre-refactor 6-tier schedule, verbatim.
    tiers = fc.ontario_health_premium_tiers
    assert [t.upper for t in tiers] == [
        Decimal("20000"),
        Decimal("36000"),
        Decimal("48000"),
        Decimal("72000"),
        Decimal("200000"),
        None,
    ]
    assert [t.cap for t in tiers] == [Decimal(c) for c in ("0", "300", "450", "600", "750", "900")]


def test_config_seed_residue_equals_default() -> None:
    """A freshly assembled config parses to exactly the cited default residue (no drift)."""
    config = assemble_tax_config(_on_cra(), label="2026-01", effective_start=_EFFECTIVE)
    assert formula_constants_from_config(config) == default_formula_constants("2026-01")


def test_to_vendor_residue_carries_all_values() -> None:
    """``to_vendor_residue`` injects the edition R1 and forwards every residue value."""
    fc = default_formula_constants("2026-01")
    residue = fc.to_vendor_residue(federal_lowest_rate=Decimal("0.14"))
    assert residue.federal_lowest_rate == Decimal("0.14")
    assert residue.bc_reduction_low == fc.bc_reduction_low
    assert residue.alberta_k5p_threshold == fc.alberta_k5p_threshold
    assert residue.yukon_k4p_rate == fc.yukon_k4p_rate
    assert len(residue.ontario_health_premium_tiers) == len(fc.ontario_health_premium_tiers)


# ── Fidelity: each formula honours its (config-sourced) parameter ───────────────


def test_ontario_health_premium_honours_config_tiers() -> None:
    default_tiers = (
        default_formula_constants("2026-01")
        .to_vendor_residue(federal_lowest_rate=Decimal("0.14"))
        .ontario_health_premium_tiers
    )
    a = Decimal("60000")
    base = ontario_v2(a, default_tiers)
    assert base > Decimal("0")  # $60k lands in a premium tier
    # A residue with no premium (single open tier at 0) yields no OHP.
    from payette.engine.vendor.payroll_calc.config import OntarioHealthPremiumTier

    zeroed = (OntarioHealthPremiumTier(upper=None, base=ZERO, rate=ZERO, cap=ZERO),)
    assert ontario_v2(a, zeroed) == Decimal("0") != base


def test_bc_reduction_honours_config_breakpoints() -> None:
    a, t4, s2 = Decimal("30000"), Decimal("500"), Decimal("400")
    low, high = Decimal("25570"), Decimal("41722")
    at_default = bc_s(a, t4, s2, low, high, Decimal("0.0356"))
    at_double = bc_s(a, t4, s2, low, high, Decimal("0.0712"))
    assert at_default != at_double  # the taper rate is honoured


def test_alberta_k5p_honours_config() -> None:
    k1p, k2p = Decimal("3000"), Decimal("2500")
    at_default = calc_k5p_alberta(k1p, k2p, Decimal("4896"), Decimal("0.25"))
    at_higher_threshold = calc_k5p_alberta(k1p, k2p, Decimal("6000"), Decimal("0.25"))
    assert at_default != at_higher_threshold


def test_yukon_k4p_honours_config() -> None:
    a, cea = Decimal("50000"), Decimal("1500")
    assert calc_k4p_yukon(a, cea, Decimal("0.064")) != calc_k4p_yukon(a, cea, Decimal("0.10"))


# ── Fidelity end-to-end: an edited config changes ``calculate`` output ──────────


def test_end_to_end_ontario_ohp_follows_edited_config(tmp_path: Path) -> None:
    """Zeroing the OHP tiers in the config lowers the Ontario provincial tax."""
    baseline_root = _write_edition(tmp_path / "a", _on_cra())
    baseline = _calc_on(baseline_root)
    assert baseline.provincial_tax > Decimal("0")  # OHP is present at this income

    no_ohp = {
        "ontario_health_premium_tiers": [
            {"upper": None, "base": "0", "rate": "0", "cap": "0", "cite": "test override"}
        ]
    }
    edited_root = _write_edition(tmp_path / "b", _on_cra(), formula_overrides=no_ohp)
    edited = _calc_on(edited_root)
    assert edited.provincial_tax < baseline.provincial_tax


def test_employer_ei_multiplier_follows_edited_config(tmp_path: Path) -> None:
    """The employer EI multiplier accessor returns the edition config's residue value."""
    edition = Edition(id=1, label="2026-01", effective_start=_EFFECTIVE)

    default_root = _write_edition(tmp_path / "a", _on_cra())
    interface.clear_cra_cache()
    assert employer_ei_multiplier(edition, cra_data_dir=default_root) == Decimal("1.4")

    edited_root = _write_edition(
        tmp_path / "b",
        _on_cra(),
        formula_overrides={"employer_ei_multiplier": {"value": "1.5", "cite": "test override"}},
    )
    interface.clear_cra_cache()
    assert employer_ei_multiplier(edition, cra_data_dir=edited_root) == Decimal("1.5")
    interface.clear_cra_cache()


def test_quebec_params_from_config_carries_and_follows_residue() -> None:
    """The Quebec residue (abatement/FTQ/Fondaction/BPA) is parsed from the config."""
    config = assemble_tax_config(_on_cra(), label="2026-01", effective_start=_EFFECTIVE)
    qc = quebec_params_from_config(config)
    assert qc is not None
    assert qc.federal_abatement == Decimal("0.165")
    assert qc.ftq_rate == Decimal("0.15")
    assert qc.fondaction_rate == Decimal("0.15")
    assert qc.basic_personal_amount == Decimal("18952")

    quebec = dict(config.quebec)
    quebec["federal_abatement"] = {"value": "0.20", "cite": "test override"}
    edited = quebec_params_from_config(config.model_copy(update={"quebec": quebec}))
    assert edited is not None
    assert edited.federal_abatement == Decimal("0.20")


# ── Completeness: a config missing residue is flagged / raises ──────────────────


def test_completeness_flags_missing_residue() -> None:
    """A config with no ``formula_constants`` reports each consumed residue gap."""
    config = TaxConfig(label="2026-01", effective_start=_EFFECTIVE)  # empty residue
    problems = validate_config_completeness(config)
    assert "Ontario Health Premium tiers (formula residue)" in problems
    assert "BC tax-reduction low breakpoint (formula residue)" in problems
    assert "Alberta K5P threshold (formula residue)" in problems
    assert "Yukon K4P rate (formula residue)" in problems
    assert "Ontario tax-reduction per-dependant amount (formula residue)" in problems
    assert "employer EI multiplier (formula residue)" in problems


def test_completeness_flags_partial_quebec_residue() -> None:
    """A present-but-partial Quebec section is flagged (a whole-absent one is not)."""
    config = assemble_tax_config(_on_cra(), label="2026-01", effective_start=_EFFECTIVE)
    quebec = dict(config.quebec)
    del quebec["federal_abatement"]
    partial = config.model_copy(update={"quebec": quebec})
    assert "Quebec federal_abatement (formula residue)" in validate_config_completeness(partial)


def test_incomplete_residue_config_raises_on_calculate(tmp_path: Path) -> None:
    """A config whose residue is incomplete raises on a pay run (never silently defaults)."""
    edition_dir = tmp_path / "2026-01"
    edition_dir.mkdir()
    config = assemble_tax_config(_on_cra(), label="2026-01", effective_start=_EFFECTIVE)
    fc = dict(config.formula_constants)
    del fc["employer_ei_multiplier"]  # drop a consumed residue value
    write_tax_config(
        config.model_copy(update={"formula_constants": fc}),
        edition_dir / TAX_CONFIG_FILENAME,
    )
    interface.clear_cra_cache()
    edition = Edition(id=1, label="2026-01", effective_start=_EFFECTIVE)
    with pytest.raises(ValueError, match="employer_ei_multiplier"):
        calculate(
            DeductionRequest(province="ON", pay_period=26, gross_pay=Decimal("2500")),
            edition,
            cra_data_dir=tmp_path,
        )
    interface.clear_cra_cache()


def test_malformed_bundled_residue_is_reported_as_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "2026-01.json").write_text('{"label": "2026-01"}', encoding="utf-8")
    monkeypatch.setattr(tax_config, "_residue_dir", lambda: tmp_path)

    with pytest.raises(tax_config.ResidueUnavailableError, match="unreadable"):
        tax_config.load_residue("2026-01")


def test_residue_labels_ignore_a_stray_file_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "2026-01.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notes copy.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(tax_config, "_residue_dir", lambda: tmp_path)

    assert tax_config.residue_labels() == ("2026-01",)
