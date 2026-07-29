"""Tests for the generic CSV importer (``imports/csv_importer``).

Cover the happy path plus every documented failure mode — missing header column,
unknown employee identifier, malformed pay date, non-numeric amount, a
non-reconciling net, and a short row — asserting each rejected row surfaces its
1-based file line number (§8). Parsing is pure, so no database is used.
"""

from __future__ import annotations

import csv
from pathlib import Path

from payette.imports.csv_importer import TEMPLATE_COLUMNS, parse_csv, write_template

_EMP = {"E001": 1, "E002": 2}


def _write(path: Path, rows: list[list[str]], *, header: list[str] | None = None) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header if header is not None else list(TEMPLATE_COLUMNS))
        writer.writerows(rows)


def _valid_row(number: str = "E001") -> list[str]:
    # gross 2000, fed 300, prov 100, cpp 120, cpp2 0, ei 30, rpp 0, union 0, other 0, net 1450
    return [
        number,
        "2026-01-31",
        "2000.00",
        "300.00",
        "100.00",
        "120.00",
        "0",
        "30.00",
        "0",
        "0",
        "0",
        "1450.00",
    ]


class TestHappyPath:
    def test_single_valid_row(self, tmp_path: Path) -> None:
        path = tmp_path / "in.csv"
        _write(path, [_valid_row()])
        result = parse_csv(path, _EMP)
        assert result.ok
        assert len(result.lines) == 1
        line = result.lines[0]
        assert line.employee_id == 1
        assert str(line.gross) == "2000.00"
        assert str(line.net) == "1450.00"

    def test_header_case_and_spaces_are_tolerated(self, tmp_path: Path) -> None:
        header = [c.replace("_", " ").title() for c in TEMPLATE_COLUMNS]
        path = tmp_path / "in.csv"
        _write(path, [_valid_row()], header=header)
        result = parse_csv(path, _EMP)
        assert result.ok and len(result.lines) == 1

    def test_write_template_is_parseable_header(self, tmp_path: Path) -> None:
        path = tmp_path / "template.csv"
        write_template(path)
        result = parse_csv(path, _EMP)
        assert result.ok and result.lines == []


class TestErrorPaths:
    def test_missing_column_reports_row_one(self, tmp_path: Path) -> None:
        header = [c for c in TEMPLATE_COLUMNS if c != "cpp2"]
        path = tmp_path / "in.csv"
        _write(path, [], header=header)
        result = parse_csv(path, _EMP)
        assert not result.ok
        assert result.errors[0].row_number == 1
        assert "cpp2" in result.errors[0].message

    def test_unknown_employee_reports_line_number(self, tmp_path: Path) -> None:
        path = tmp_path / "in.csv"
        _write(path, [_valid_row("NOPE")])
        result = parse_csv(path, _EMP)
        assert not result.ok
        assert result.errors[0].row_number == 2
        assert "Unknown employee" in result.errors[0].message

    def test_bad_date_reports_line_number(self, tmp_path: Path) -> None:
        row = _valid_row()
        row[1] = "31-01-2026"
        path = tmp_path / "in.csv"
        _write(path, [row])
        result = parse_csv(path, _EMP)
        assert result.errors[0].row_number == 2
        assert "pay date" in result.errors[0].message.lower()

    def test_non_numeric_amount_reports_line_number(self, tmp_path: Path) -> None:
        row = _valid_row()
        row[2] = "two thousand"
        path = tmp_path / "in.csv"
        _write(path, [row])
        result = parse_csv(path, _EMP)
        assert result.errors[0].row_number == 2

    def test_non_reconciling_net_is_rejected(self, tmp_path: Path) -> None:
        row = _valid_row()
        row[-1] = "9999.99"  # net no longer equals gross - deductions
        path = tmp_path / "in.csv"
        _write(path, [row])
        result = parse_csv(path, _EMP)
        assert not result.ok
        assert result.errors[0].row_number == 2

    def test_good_and_bad_rows_are_separated(self, tmp_path: Path) -> None:
        path = tmp_path / "in.csv"
        _write(path, [_valid_row("E001"), _valid_row("NOPE"), _valid_row("E002")])
        result = parse_csv(path, _EMP)
        assert len(result.lines) == 2
        assert len(result.errors) == 1
        assert result.errors[0].row_number == 3  # the middle (bad) row

    def test_empty_file_reports_error(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.csv"
        path.write_text("", encoding="utf-8")
        result = parse_csv(path, _EMP)
        assert not result.ok
        assert result.errors[0].row_number == 1


class TestColumnOrdering:
    """Extra/reordered header columns must never crash the per-row parse (§8)."""

    def test_reordered_header_full_row_parses(self, tmp_path: Path) -> None:
        # A leading extra column shifts every field's index; a full-width row is fine.
        header = ["extra", *TEMPLATE_COLUMNS]
        path = tmp_path / "in.csv"
        _write(path, [["x", *_valid_row()]], header=header)
        result = parse_csv(path, _EMP)
        assert result.ok
        assert len(result.lines) == 1
        assert result.lines[0].employee_id == 1

    def test_reordered_header_short_row_is_row_error_not_crash(self, tmp_path: Path) -> None:
        # 'net' now sits at index 12; a 12-cell row lacks it. The old guard compared
        # against the column *count* (12) and let row[12] raise IndexError; the fix
        # guards against the max index used, so this is a clean per-row error.
        header = ["extra", *TEMPLATE_COLUMNS]
        path = tmp_path / "in.csv"
        _write(path, [["x", *_valid_row()[:11]]], header=header)
        result = parse_csv(path, _EMP)
        assert not result.lines
        assert len(result.errors) == 1
        assert result.errors[0].row_number == 2
