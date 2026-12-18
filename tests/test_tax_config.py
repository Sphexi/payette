"""Tests for the consolidated tax-config artifact.

Covers the format model, ``CraData`` ⇄ JSON round-trip, config assembly, the
citation gate, the decimal-string rule, completeness
validation, and the engine reading its edition data from the config —
including a penny-for-penny crosscheck that calculating from a config-only edition
matches calculating from the CSVs.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from payette.engine.tax_config import (
    SCHEMA_VERSION,
    TAX_CONFIG_FILENAME,
    CitedValue,
    CraDataModel,
    TaxConfig,
    assemble_tax_config,
    build_and_write_edition_config,
    build_edition_config,
    config_from_json,
    config_to_json,
    cra_data_from_config,
    load_tax_config,
    validate_config_completeness,
    write_tax_config,
)
from payette.engine.vendor.payroll_calc.config import YR
from payette.engine.vendor.payroll_calc.data.loader import load_cra_data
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


def _sample_cra_data() -> CraData:
    """A small but structurally representative CraData for round-trip tests."""
    federal = JurisdictionParams(
        brackets=[
            TaxBracket(threshold=Decimal("0"), rate=Decimal("0.15"), constant=Decimal("0")),
            TaxBracket(threshold=Decimal("57375"), rate=Decimal("0.205"), constant=Decimal("2869")),
        ],
        basic_personal_amount_label="BPAF",
        cea=Decimal("1500"),
        index_rate=Decimal("0.027"),
    )
    ontario = JurisdictionParams(
        brackets=[
            TaxBracket(threshold=Decimal("0"), rate=Decimal("0.0505"), constant=Decimal("0"))
        ],
        basic_personal_amount=Decimal("12747"),
        s2=Decimal("12747"),
        v1_tiers=[
            V1Tier(threshold=Decimal("5818"), rate=Decimal("0.20")),
            V1Tier(threshold=Decimal("7446"), rate=Decimal("0.36")),
        ],
    )
    return CraData(
        federal=federal,
        provinces={"ON": ontario},
        outside_canada=JurisdictionParams(surtax=Decimal("0.48")),
        federal_claim_codes=[
            ClaimCode(
                code=1,
                tc_from=None,
                tc_to=Decimal("16452"),
                tc=Decimal("16452"),
                k1=Decimal("2467.80"),
            ),
        ],
        provincial_claim_codes={
            "ON": [
                ClaimCode(
                    code=1,
                    tc_from=None,
                    tc_to=Decimal("12747"),
                    tc=Decimal("12747"),
                    k1=Decimal("643.72"),
                ),
            ],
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
        qpp=None,
        ei=EiParams(
            max_insurable=Decimal("68500"),
            employee_rate=Decimal("0.0163"),
            employer_rate=Decimal("0.02282"),
            max_employee_premium=Decimal("1116.55"),
            max_employer_premium=Decimal("1563.17"),
        ),
        ei_qc=EiParams(
            max_insurable=Decimal("68500"),
            employee_rate=Decimal("0.0130"),
            employer_rate=Decimal("0.0182"),
            max_employee_premium=Decimal("890.50"),
            max_employer_premium=Decimal("1246.70"),
        ),
        qpip=QpipParams(
            max_insurable=Decimal("103000"),
            employee_rate=Decimal("0.00430"),
            employer_rate=Decimal("0.00602"),
            max_employee_premium=Decimal("442.90"),
            max_employer_premium=Decimal("620.06"),
        ),
    )


def test_cra_data_round_trips_through_model() -> None:
    """CraData → model → CraData reconstructs the exact dataclass."""
    cra = _sample_cra_data()
    rebuilt = CraDataModel.from_cra_data(cra).to_cra_data()
    assert rebuilt == cra


def test_assemble_write_load_round_trip(tmp_path: Path) -> None:
    """A config assembled, written, and re-loaded reconstructs the CraData."""
    cra = _sample_cra_data()
    config = assemble_tax_config(
        cra,
        label="2026-01",
        effective_start=date(2026, 1, 1),
        source_edition="T4127 122nd ed.",
        csv_source_checksum="abc123",
    )
    path = tmp_path / TAX_CONFIG_FILENAME
    write_tax_config(config, path)

    reloaded = load_tax_config(path)
    assert reloaded.label == "2026-01"
    assert reloaded.effective_start == date(2026, 1, 1)
    assert reloaded.schema_version == SCHEMA_VERSION
    assert reloaded.provenance.builder == "downloader"
    assert reloaded.provenance.csv_source_checksum == "abc123"
    assert cra_data_from_config(reloaded) == cra


def test_residue_is_present_and_cited() -> None:
    """The PDF-transcribed residue is assembled with citations."""
    config = assemble_tax_config(
        _sample_cra_data(), label="2026-01", effective_start=date(2026, 1, 1)
    )
    assert config.formula_constants["bpaf"]["max"]["value"] == "16452"  # type: ignore[index]
    assert config.formula_constants["bpaf"]["max"]["cite"]  # type: ignore[index]
    assert config.quebec["basic_personal_amount"]["value"] == "18952"  # type: ignore[index]
    assert config.formula_constants["employer_ei_multiplier"]["value"] == "1.4"  # type: ignore[index]


def test_decimals_serialize_as_strings_not_floats() -> None:
    """No monetary value is emitted as a JSON float."""
    config = assemble_tax_config(
        _sample_cra_data(), label="2026-01", effective_start=date(2026, 1, 1)
    )
    raw = json.loads(config_to_json(config))
    # A representative rate and a claim-code credit must be strings.
    assert isinstance(raw["cra"]["federal"]["brackets"][0]["rate"], str)
    assert isinstance(raw["cra"]["federal_claim_codes"][0]["k1"], str)
    assert isinstance(raw["cra"]["cpp"]["ympe"], str)


def test_cited_value_rejects_empty_citation() -> None:
    """A cited leaf with no citation is rejected (enforced by schema)."""
    with pytest.raises(ValidationError):
        CitedValue(value=Decimal("1"), cite="")


def test_config_rejects_unparseable_decimal() -> None:
    """A non-numeric where a Decimal is required fails validation on load."""
    config = assemble_tax_config(
        _sample_cra_data(), label="2026-01", effective_start=date(2026, 1, 1)
    )
    raw = json.loads(config_to_json(config))
    raw["cra"]["cpp"]["ympe"] = "not-a-number"
    with pytest.raises(ValidationError):
        config_from_json(json.dumps(raw))


def test_config_requires_label() -> None:
    """An empty edition label is rejected."""
    with pytest.raises(ValidationError):
        TaxConfig(label="", effective_start=date(2026, 1, 1))


@pytest.mark.skipif(
    not os.environ.get("PAYETTE_TEST_CRA_DIR"),
    reason="PAYETTE_TEST_CRA_DIR with real 2026-01 CSVs not set",
)
def test_real_cra_csvs_round_trip() -> None:
    """The real 21-CSV parsed data round-trips losslessly through the config."""
    base = Path(os.environ["PAYETTE_TEST_CRA_DIR"])
    data_dir = base if (base / f"ei-01-{YR}e.csv").is_file() else base / "2026-01"
    if not (data_dir / f"ei-01-{YR}e.csv").is_file():
        pytest.skip("real CRA CSVs not found under PAYETTE_TEST_CRA_DIR")
    cra = load_cra_data(data_dir)
    config = assemble_tax_config(cra, label="2026-01", effective_start=date(2026, 1, 1))
    text = config_to_json(config)
    assert cra_data_from_config(config_from_json(text)) == cra


@pytest.mark.skipif(
    not os.environ.get("PAYETTE_TEST_CRA_DIR"),
    reason="PAYETTE_TEST_CRA_DIR with real 2026-01 CSVs not set",
)
def test_engine_calc_via_config_matches_via_csvs(tmp_path: Path) -> None:
    """A pay-run calculation from a config-only edition equals one from the CSVs."""
    from payette.engine import interface
    from payette.engine.editions import Edition
    from payette.engine.interface import DeductionRequest, calculate

    base = Path(os.environ["PAYETTE_TEST_CRA_DIR"])
    real = base if (base / f"ei-01-{YR}e.csv").is_file() else base / "2026-01"
    if not (real / f"ei-01-{YR}e.csv").is_file():
        pytest.skip("real CRA CSVs not found under PAYETTE_TEST_CRA_DIR")

    # CSV-only edition directory.
    csv_root = tmp_path / "csv"
    csv_dir = csv_root / "2026-01"
    csv_dir.mkdir(parents=True)
    for csv_file in real.glob("*.csv"):
        shutil.copy(csv_file, csv_dir)

    # Config-only edition directory (the config built from those same CSVs).
    cfg_root = tmp_path / "cfg"
    cfg_dir = cfg_root / "2026-01"
    cfg_dir.mkdir(parents=True)
    write_tax_config(
        build_edition_config(csv_dir, label="2026-01", effective_start=date(2026, 1, 1)),
        cfg_dir / TAX_CONFIG_FILENAME,
    )
    assert not any(cfg_dir.glob("*.csv"))

    edition = Edition(id=1, label="2026-01", effective_start=date(2026, 1, 1))
    for province, gross in (("ON", "2000"), ("AB", "3500"), ("BC", "1200")):
        request = DeductionRequest(
            province=province,
            pay_period=26,
            gross_pay=Decimal(gross),
            federal_claim_code=1,
            provincial_claim_code=1,
        )
        interface.clear_cra_cache()
        via_csv = calculate(request, edition, cra_data_dir=csv_root)
        interface.clear_cra_cache()
        via_config = calculate(request, edition, cra_data_dir=cfg_root)
        interface.clear_cra_cache()
        assert via_config == via_csv, province


def _complete_cra_data() -> CraData:
    """A CraData with every piece :func:`validate_config_completeness` requires."""
    cra = _sample_cra_data()
    cra.qpp = cra.cpp  # Quebec QPP table present
    for province in ("AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "SK", "YT"):
        cra.provinces[province] = JurisdictionParams(
            brackets=[
                TaxBracket(threshold=Decimal("0"), rate=Decimal("0.1"), constant=Decimal("0"))
            ]
        )
        cra.provincial_claim_codes[province] = [
            ClaimCode(code=1, tc_from=None, tc_to=Decimal("1"), tc=Decimal("1"), k1=Decimal("0"))
        ]
    return cra


def test_completeness_flags_missing_pieces_on_empty_config() -> None:
    """An empty config reports the federal, provincial, and Quebec gaps."""
    config = assemble_tax_config(CraData(), label="2026-01", effective_start=date(2026, 1, 1))
    problems = validate_config_completeness(config)
    assert "federal income-tax brackets" in problems
    assert "federal claim-code table" in problems
    assert "CPP parameters" in problems
    assert "EI parameters" in problems
    assert "ON income-tax brackets" in problems
    assert "QPIP parameters (Quebec)" in problems


def test_completeness_passes_for_complete_config() -> None:
    """A config with every required table reports no problems."""
    config = assemble_tax_config(
        _complete_cra_data(), label="2026-01", effective_start=date(2026, 1, 1)
    )
    assert validate_config_completeness(config) == []


def test_completeness_flags_a_single_missing_province() -> None:
    """Dropping one province's claim codes is reported precisely."""
    cra = _complete_cra_data()
    del cra.provincial_claim_codes["BC"]
    config = assemble_tax_config(cra, label="2026-01", effective_start=date(2026, 1, 1))
    problems = validate_config_completeness(config)
    assert problems == ["BC claim-code table"]


def test_engine_reads_config_when_no_csvs_present(tmp_path: Path) -> None:
    """The engine loads CraData from tax_config.json alone (no CSVs on disk)."""
    from payette.engine import interface
    from payette.engine.editions import Edition

    root = tmp_path / "cra_data"
    edition_dir = root / "2026-01"
    edition_dir.mkdir(parents=True)
    cra = _sample_cra_data()
    write_tax_config(
        assemble_tax_config(cra, label="2026-01", effective_start=date(2026, 1, 1)),
        edition_dir / TAX_CONFIG_FILENAME,
    )
    assert not any(edition_dir.glob("*.csv"))  # config only, no CSVs

    interface.clear_cra_cache()
    edition = Edition(id=1, label="2026-01", effective_start=date(2026, 1, 1))
    try:
        loaded = interface._load_edition_bundle(edition, root).cra
        assert loaded == cra
    finally:
        interface.clear_cra_cache()


def test_build_edition_config_raises_on_missing_csvs(tmp_path: Path) -> None:
    """Assembly from an empty dir raises — justifying the downloader's best-effort catch."""
    with pytest.raises(Exception):  # noqa: B017 - loader raises FileNotFoundError-ish
        build_edition_config(tmp_path, label="2026-01", effective_start=date(2026, 1, 1))


@pytest.mark.skipif(
    not os.environ.get("PAYETTE_TEST_CRA_DIR"),
    reason="PAYETTE_TEST_CRA_DIR with real 2026-01 CSVs not set",
)
def test_build_and_write_edition_config_from_real_csvs(tmp_path: Path) -> None:
    """The edition-dir builder writes a valid tax_config.json that round-trips."""
    base = Path(os.environ["PAYETTE_TEST_CRA_DIR"])
    src = base if (base / f"ei-01-{YR}e.csv").is_file() else base / "2026-01"
    if not (src / f"ei-01-{YR}e.csv").is_file():
        pytest.skip("real CRA CSVs not found under PAYETTE_TEST_CRA_DIR")

    dst = tmp_path / "2026-01"
    dst.mkdir()
    for csv_file in src.glob("*.csv"):
        shutil.copy(csv_file, dst)

    path = build_and_write_edition_config(
        dst,
        label="2026-01",
        effective_start=date(2026, 1, 1),
        csv_source_checksum="abc123",
    )
    assert path == dst / TAX_CONFIG_FILENAME
    assert path.is_file()

    config = load_tax_config(path)
    assert config.provenance.builder == "downloader"
    assert config.provenance.csv_source_checksum == "abc123"
    assert cra_data_from_config(config) == load_cra_data(dst)
