"""Tests for how the vendored CRA loader locates and parses an edition's CSVs."""

from __future__ import annotations

import os
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from payette.engine.vendor.payroll_calc.data.loader import (
    _find_csv,
    _load_brackets,
    load_cra_data,
)

_REAL_CRA_DIR = os.environ.get("PAYETTE_TEST_CRA_DIR")


def _touch(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).write_text("", encoding="utf-8")


@pytest.mark.parametrize("name", ["ei-01-26e.csv", "ei-07-26e.csv", "ei-01-27e.csv"])
def test_find_csv_accepts_any_month_and_year(tmp_path: Path, name: str) -> None:
    _touch(tmp_path, name)
    years: set[str] = set()

    found = _find_csv(tmp_path, "ei", years)

    assert found.name == name
    assert years == {name[-7:-5]}


def test_find_csv_ignores_a_longer_stem_with_the_same_prefix(tmp_path: Path) -> None:
    _touch(tmp_path, "cpp-qpp-addntl-01-26e.csv", "cpp-qpp-scnd-addntl-01-26e.csv")

    found = _find_csv(tmp_path, "cpp-qpp-addntl", set())

    assert found.name == "cpp-qpp-addntl-01-26e.csv"


def test_find_csv_refuses_two_files_for_one_table(tmp_path: Path) -> None:
    _touch(tmp_path, "ei-01-26e.csv", "ei-07-26e.csv")

    with pytest.raises(ValueError, match="More than one"):
        _find_csv(tmp_path, "ei", set())


def test_find_csv_reports_a_missing_table(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="qpip"):
        _find_csv(tmp_path, "qpip", set())


@pytest.mark.skipif(not _REAL_CRA_DIR, reason="PAYETTE_TEST_CRA_DIR with real 2026-01 CSVs not set")
def test_july_style_mixed_months_load_the_same_data_and_mixed_years_are_refused(
    tmp_path: Path,
) -> None:
    source = Path(str(_REAL_CRA_DIR)) / "2026-01"
    if not source.is_dir():
        pytest.skip("real CRA CSVs not found under PAYETTE_TEST_CRA_DIR")
    july = tmp_path / "july"
    shutil.copytree(source, july, ignore=shutil.ignore_patterns("*.json", "*.sig"))
    (july / "cc-bc-01-26e.csv").rename(july / "cc-bc-07-26e.csv")
    mixed = tmp_path / "mixed"
    shutil.copytree(july, mixed)
    (mixed / "ei-01-26e.csv").rename(mixed / "ei-01-27e.csv")

    assert load_cra_data(july) == load_cra_data(source)
    with pytest.raises(ValueError, match="several tax years"):
        load_cra_data(mixed)


_TABLE_HEADER = '"Table 8.1",,,,\n,,1st,2nd,3rd,4th\n'


def _brackets(tmp_path: Path, rows: str) -> list[tuple[Decimal, Decimal, Decimal]]:
    table = tmp_path / "rtsncmtrshldcnstnt-01-27e.csv"
    table.write_text(_TABLE_HEADER + rows, encoding="utf-8")
    _, provinces = _load_brackets(table)
    return [(b.threshold, b.rate, b.constant) for b in provinces["AB"].brackets]


def test_load_brackets_reads_a_blank_first_threshold_as_zero_and_keeps_every_bracket(
    tmp_path: Path,
) -> None:
    rows = 'AB,A,,"62,424","157,344",\n,V,0.08,0.1,0.12,\n,KP,0,"1,248","4,395",\n'

    brackets = _brackets(tmp_path, rows)

    assert brackets == [
        (Decimal("0"), Decimal("0.08"), Decimal("0")),
        (Decimal("62424"), Decimal("0.1"), Decimal("1248")),
        (Decimal("157344"), Decimal("0.12"), Decimal("4395")),
    ]


def test_load_brackets_keeps_a_bracket_marked_with_a_footnote(tmp_path: Path) -> None:
    rows = 'AB,A,0,"142,520*",,\n,V,0.095,0.19,,\n,KP,0,"6,464*",,\n'

    brackets = _brackets(tmp_path, rows)

    assert brackets[-1] == (Decimal("142520"), Decimal("0.19"), Decimal("6464"))


def test_load_brackets_refuses_a_blank_inside_a_bracket(tmp_path: Path) -> None:
    rows = "AB,A,0,,,\n,V,0.08,0.1,,\n,KP,0,1248,,\n"

    with pytest.raises(ValueError, match="incomplete bracket"):
        _brackets(tmp_path, rows)
