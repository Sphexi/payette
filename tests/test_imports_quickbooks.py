"""Tests for the QuickBooks Journal parser (``imports/quickbooks``).

The real export is sensitive PII and gitignored, so these build a **synthetic**
``.xlsx`` that mirrors the captured QuickBooks Online "Journal" layout (header
row; per-paycheque blocks of a net line, a wages debit, a Federal-Taxes credit,
and a balancing total) and assert the parser derives the right gross / lumped
withholding / net and pay period, and reports unmatched employees by row.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from payette.imports.quickbooks import parse_journal_xlsx

_BY_NAME = {"molly cameron": 1, "maryn cameron": 2}


def _paycheque_block(
    ws: object,
    *,
    pay_date: str,
    name: str,
    period: str,
    gross: float,
    net: float,
    txn: int,
) -> None:
    """Append one Journal paycheque block (header + wages + tax + balance)."""
    lump = round(gross - net, 2)
    ws.append(
        [
            None,
            pay_date,
            "Paycheque",
            txn,
            name,
            f"Pay Period: {period}",
            "Main Account COH",
            None,
            net,
        ]
    )  # type: ignore[attr-defined]
    ws.append([None, None, None, None, None, "Gross Pay", "Payroll Expenses:Wages", gross, None])  # type: ignore[attr-defined]
    ws.append(
        [
            None,
            None,
            None,
            None,
            None,
            "Federal Taxes",
            "Payroll Liabilities:Federal Taxes",
            None,
            lump,
        ]
    )  # type: ignore[attr-defined]
    ws.append([None, None, None, None, None, None, None, gross, gross])  # type: ignore[attr-defined]
    ws.append([])  # type: ignore[attr-defined]


def _build_journal(path: Path, blocks: list[dict[str, object]]) -> None:
    wb = Workbook()
    ws = wb.active
    ws.append(["Owner Name"])
    ws.append(["Journal"])
    ws.append(["All Dates"])
    ws.append([])
    ws.append(
        [
            None,
            "Date",
            "Transaction Type",
            "#",
            "Name",
            "Memo/Description",
            "Account",
            "Debit",
            "Credit",
        ]
    )
    for block in blocks:
        _paycheque_block(ws, **block)  # type: ignore[arg-type]
    wb.save(path)


class TestParseJournal:
    def test_parses_blocks_into_draft_lines(self, tmp_path: Path) -> None:
        path = tmp_path / "journal.xlsx"
        _build_journal(
            path,
            [
                {
                    "pay_date": "03/01/2024",
                    "name": "Molly Cameron",
                    "period": "02/01/2024-02/29/2024",
                    "gross": 400.0,
                    "net": 354.56,
                    "txn": 2,
                },
                {
                    "pay_date": "03/01/2024",
                    "name": "Maryn Cameron",
                    "period": "02/01/2024-02/29/2024",
                    "gross": 500.0,
                    "net": 430.00,
                    "txn": 1,
                },
            ],
        )
        result = parse_journal_xlsx(path, _BY_NAME)
        assert result.ok
        assert len(result.lines) == 2

        molly = result.lines[0]
        assert molly.employee_id == 1
        assert molly.gross == Decimal("400")
        assert molly.net == Decimal("354.56")
        # The whole withholding lump lands in federal_tax (draft, to be split).
        assert molly.federal_tax == molly.gross - molly.net
        assert molly.cpp == 0 and molly.ei == 0
        assert molly.period_start is not None
        assert molly.period_start.isoformat() == "2024-02-01"
        assert molly.period_end.isoformat() == "2024-02-29"

    def test_unknown_employee_becomes_row_error(self, tmp_path: Path) -> None:
        path = tmp_path / "journal.xlsx"
        _build_journal(
            path,
            [
                {
                    "pay_date": "03/01/2024",
                    "name": "Stranger Danger",
                    "period": "02/01/2024-02/29/2024",
                    "gross": 400.0,
                    "net": 354.56,
                    "txn": 9,
                }
            ],
        )
        result = parse_journal_xlsx(path, _BY_NAME)
        assert not result.ok
        assert len(result.lines) == 0
        assert "Unknown employee" in result.errors[0].message

    def test_not_a_journal_reports_error(self, tmp_path: Path) -> None:
        wb = Workbook()
        ws = wb.active
        ws.append(["some", "other", "spreadsheet"])
        ws.append(["1", "2", "3"])
        path = tmp_path / "other.xlsx"
        wb.save(path)
        result = parse_journal_xlsx(path, _BY_NAME)
        assert not result.ok
        assert "Journal" in result.errors[0].message


class TestAmbiguousNames:
    """A name shared by more than one employee is reported, never guessed."""

    def test_ambiguous_name_is_row_error(self, tmp_path: Path) -> None:
        path = tmp_path / "journal.xlsx"
        _build_journal(
            path,
            [
                {
                    "pay_date": "03/01/2024",
                    "name": "John Smith",
                    "period": "02/01/2024-02/29/2024",
                    "gross": 400.0,
                    "net": 354.56,
                    "txn": 2,
                }
            ],
        )
        # "john smith" maps to two employees, so it is excluded from the resolvable
        # map and flagged as ambiguous — the parser must not misattribute it.
        result = parse_journal_xlsx(path, {}, {"john smith"})
        assert not result.lines
        assert len(result.errors) == 1
        assert "more than one employee" in result.errors[0].message


class TestResourceCaps:
    """G11: refuse a hostile/oversized spreadsheet before it exhausts memory."""

    def _one_block(self, path: Path) -> None:
        _build_journal(
            path,
            [
                {
                    "pay_date": "03/01/2024",
                    "name": "Molly Cameron",
                    "period": "02/01/2024-02/29/2024",
                    "gross": 400.0,
                    "net": 354.56,
                    "txn": 2,
                }
            ],
        )

    def test_oversize_file_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "journal.xlsx"
        self._one_block(path)
        monkeypatch.setattr("payette.imports.quickbooks._MAX_XLSX_BYTES", 10)
        with pytest.raises(ValueError, match="too large"):
            parse_journal_xlsx(path, _BY_NAME)

    def test_too_many_rows_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "journal.xlsx"
        self._one_block(path)  # a handful of rows, well over a cap of 3
        monkeypatch.setattr("payette.imports.quickbooks._MAX_XLSX_ROWS", 3)
        with pytest.raises(ValueError, match="rows"):
            parse_journal_xlsx(path, _BY_NAME)
