"""Tests for tax-config edition administration.

Covers the register/overwrite primitive and the register-from-disk / scan /
finalized-run-count service that reconcile shared-on-disk CRA data with a vault's
per-vault ``cra_edition`` registration (the "data on disk but unregistered" fix).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from payette.db import connect, execute, init_db
from payette.engine.editions import get_edition, register_or_replace_edition
from payette.engine.tax_config import (
    TAX_CONFIG_FILENAME,
    assemble_tax_config,
    load_residue,
    write_tax_config,
)
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.services.tax_config_service import (
    ConfigImportError,
    EditionAlreadyRegisteredError,
    EditionDataMissingError,
    finalized_run_count,
    import_config_file,
    register_from_disk,
    scan_on_disk_editions,
    unregistered_on_disk,
)

_RESIDUE_2026_01 = load_residue("2026-01")


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A fresh, initialised database for one test (the 'current vault')."""
    path = tmp_path / "vault.db"
    init_db(path)
    return path


@pytest.fixture
def cra_data_dir(tmp_path: Path) -> Path:
    """An empty CRA-data root."""
    root = tmp_path / "cra_data"
    root.mkdir()
    return root


def _write_edition_on_disk(
    cra_data_dir: Path,
    label: str,
    *,
    effective_start: date,
    checksum: str | None = "deadbeef",
    with_csv: bool = True,
) -> Path:
    """Write an edition directory with a tax_config.json (and optionally a CSV)."""
    edition_dir = cra_data_dir / label
    edition_dir.mkdir()
    config = assemble_tax_config(
        CraData(),
        label=label,
        effective_start=effective_start,
        csv_source_checksum=checksum,
        residue=_RESIDUE_2026_01,
    )
    write_tax_config(config, edition_dir / TAX_CONFIG_FILENAME)
    if with_csv:
        (edition_dir / "ei-01-26e.csv").write_bytes(b"placeholder")
    return edition_dir


# ── register_or_replace_edition ──────────────────────────────────────────


def test_register_or_replace_inserts_then_updates_in_place(db_path: Path) -> None:
    """A second call updates the same row (id preserved), not a duplicate."""
    first = register_or_replace_edition(
        "2026-01", date(2026, 1, 1), source_checksum="aaa", db_path=db_path
    )
    second = register_or_replace_edition(
        "2026-01", date(2026, 1, 1), source_checksum="bbb", db_path=db_path
    )
    assert second.id == first.id  # in-place update keeps the id (FKs stay valid)
    assert second.source_checksum == "bbb"

    with connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM cra_edition").fetchone()
    assert row[0] == 1


# ── scan / unregistered ──────────────────────────────────────────────────


def test_scan_finds_on_disk_edition_and_marks_unregistered(
    db_path: Path, cra_data_dir: Path
) -> None:
    """An on-disk edition with no vault row is reported as unregistered."""
    _write_edition_on_disk(cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))

    scanned = scan_on_disk_editions(cra_data_dir=cra_data_dir, db_path=db_path)
    assert [e.label for e in scanned] == ["2026-01"]
    assert scanned[0].has_config is True
    assert scanned[0].has_csvs is True
    assert scanned[0].registered is False
    assert scanned[0].effective_start == date(2026, 1, 1)

    assert [e.label for e in unregistered_on_disk(cra_data_dir=cra_data_dir, db_path=db_path)] == [
        "2026-01"
    ]


def test_scan_skips_temp_and_empty_dirs(db_path: Path, cra_data_dir: Path) -> None:
    """Partial-download temp dirs and empty dirs are ignored."""
    (cra_data_dir / ".download-2026-01-abc").mkdir()  # unsafe label → skipped
    (cra_data_dir / "empty").mkdir()  # no config, no csv → skipped
    _write_edition_on_disk(cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))

    scanned = scan_on_disk_editions(cra_data_dir=cra_data_dir, db_path=db_path)
    assert [e.label for e in scanned] == ["2026-01"]


# ── register_from_disk ───────────────────────────────────────────────────


def test_register_from_disk_registers_with_config_metadata(
    db_path: Path, cra_data_dir: Path
) -> None:
    """Registration reads effective_start + checksum from tax_config.json."""
    _write_edition_on_disk(
        cra_data_dir, "2026-07", effective_start=date(2026, 7, 1), checksum="cafef00d"
    )
    edition = register_from_disk("2026-07", cra_data_dir=cra_data_dir, db_path=db_path)
    assert edition.effective_start == date(2026, 7, 1)
    assert edition.source_checksum == "cafef00d"
    assert get_edition("2026-07", db_path=db_path) is not None


def test_register_from_disk_refuses_duplicate_without_replace(
    db_path: Path, cra_data_dir: Path
) -> None:
    """A second register without allow_replace is refused; with it, it updates."""
    _write_edition_on_disk(cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))
    first = register_from_disk("2026-01", cra_data_dir=cra_data_dir, db_path=db_path)

    with pytest.raises(EditionAlreadyRegisteredError):
        register_from_disk("2026-01", cra_data_dir=cra_data_dir, db_path=db_path)

    replaced = register_from_disk(
        "2026-01", cra_data_dir=cra_data_dir, db_path=db_path, allow_replace=True
    )
    assert replaced.id == first.id


def test_register_from_disk_raises_when_no_data(db_path: Path, cra_data_dir: Path) -> None:
    """An edition dir with neither config nor CSVs is rejected."""
    (cra_data_dir / "2026-01").mkdir()
    with pytest.raises(EditionDataMissingError):
        register_from_disk("2026-01", cra_data_dir=cra_data_dir, db_path=db_path)


def test_register_from_disk_without_config_uses_label_date(
    db_path: Path, cra_data_dir: Path
) -> None:
    """An older edition (CSVs only, no config) registers with a label-derived date."""
    edition_dir = cra_data_dir / "2026-01"
    edition_dir.mkdir()
    (edition_dir / "ei-01-26e.csv").write_bytes(b"placeholder")
    edition = register_from_disk("2026-01", cra_data_dir=cra_data_dir, db_path=db_path)
    assert edition.effective_start == date(2026, 1, 1)
    assert edition.source_checksum is None


# ── finalized_run_count ──────────────────────────────────────────────────


def test_finalized_run_count_counts_only_finalized(db_path: Path, cra_data_dir: Path) -> None:
    """Only finalized native runs pinning the edition are counted."""
    _write_edition_on_disk(cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))
    edition = register_from_disk("2026-01", cra_data_dir=cra_data_dir, db_path=db_path)

    with connect(db_path) as conn:
        for index, status in enumerate(("finalized", "finalized", "draft")):
            day = 15 + index  # pay_run.pay_date is UNIQUE
            execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, edition_id, origin, status, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"2026-01-{day}",
                    "2026-01-01",
                    f"2026-01-{day}",
                    26,
                    edition.id,
                    "native",
                    status,
                    "2026-01-15T00:00:00",
                ),
            )

    assert finalized_run_count("2026-01", db_path=db_path) == 2
    assert finalized_run_count("2026-07", db_path=db_path) == 0  # unregistered → 0


# ── import_config_file ───────────────────────────────────────────────────


def _write_source_config(tmp_path: Path, label: str, effective_start: date) -> Path:
    """Write a standalone tax_config.json outside the CRA-data root (to import)."""
    src = tmp_path / f"{label}.json"
    config = assemble_tax_config(
        CraData(), residue=_RESIDUE_2026_01, label=label, effective_start=effective_start
    )
    write_tax_config(config, src)
    return src


def test_import_registers_and_reports_missing_csvs(
    tmp_path: Path, db_path: Path, cra_data_dir: Path
) -> None:
    """Importing a standalone config registers it and flags that CSVs are absent."""
    src = _write_source_config(tmp_path, "2026-07", date(2026, 7, 1))
    result = import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)

    assert result.label == "2026-07"
    assert result.has_csvs is False
    assert result.replaced is False
    assert (cra_data_dir / "2026-07" / TAX_CONFIG_FILENAME).is_file()
    assert get_edition("2026-07", db_path=db_path) is not None


def test_import_reports_csvs_present(tmp_path: Path, db_path: Path, cra_data_dir: Path) -> None:
    """When the edition dir already has CSVs, import reports it as calculable."""
    (cra_data_dir / "2026-01").mkdir()
    (cra_data_dir / "2026-01" / "ei-01-26e.csv").write_bytes(b"placeholder")
    src = _write_source_config(tmp_path, "2026-01", date(2026, 1, 1))

    result = import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)
    assert result.has_csvs is True


def test_import_invalid_file_raises(tmp_path: Path, db_path: Path, cra_data_dir: Path) -> None:
    """A non-tax-config file is rejected."""
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ConfigImportError):
        import_config_file(bad, cra_data_dir=cra_data_dir, db_path=db_path)


def test_import_refuses_existing_without_replace_then_overwrites(
    tmp_path: Path, db_path: Path, cra_data_dir: Path
) -> None:
    """Re-import is refused without overwrite; with it, it replaces in place."""
    src = _write_source_config(tmp_path, "2026-01", date(2026, 1, 1))
    first = import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)

    with pytest.raises(ConfigImportError):
        import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)

    result = import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path, allow_replace=True)
    assert result.replaced is True
    assert result.edition.id == first.edition.id


def test_import_rejects_unsafe_label(tmp_path: Path, db_path: Path, cra_data_dir: Path) -> None:
    """A config whose label is not a safe path segment is rejected (no traversal)."""
    src = tmp_path / "evil.json"
    # Hand-craft JSON with a traversal label (passes the model's min_length, fails
    # the edition-label path-safety check).
    config = assemble_tax_config(
        CraData(), residue=_RESIDUE_2026_01, label="x", effective_start=date(2026, 1, 1)
    )
    raw = config.model_dump(mode="json")
    raw["label"] = "../evil"
    src.write_text(__import__("json").dumps(raw), encoding="utf-8")

    with pytest.raises(ConfigImportError):
        import_config_file(src, cra_data_dir=cra_data_dir, db_path=db_path)
    assert not (cra_data_dir / ".." / "evil").exists()
