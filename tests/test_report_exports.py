"""Fixed-format writer tests for the report export layer.

Golden / round-trip coverage for the CSV, XLSX, and IIF writers plus a PDF smoke
test, and the uniform-dispatch format guard. Money is asserted exactly: the CSV
writes plain two-decimal strings (no thousands separators, so it re-imports), the
XLSX preserves the exact :class:`~decimal.Decimal` value at 2 dp with a money
number format (never a float), and the IIF journal nets to zero per
transaction with debits positive / credits negative.
"""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from payette.output import reports
from payette.services.reporting import (
    ACCT_CPP,
    ACCT_EI,
    ACCT_FEDERAL_TAX,
    ACCT_NET,
    ACCT_WAGES,
    JournalEntry,
    JournalPosting,
    JournalReport,
    TrialBalanceReport,
    TrialBalanceRow,
)


def _sample_table() -> reports.ReportTable:
    """A small generic report table with money and text columns."""
    columns = (
        reports.ReportColumn("Name"),
        reports.ReportColumn("Gross", is_money=True),
        reports.ReportColumn("Net", is_money=True),
    )
    rows = (
        reports.ReportRow(("Jane Doe", Decimal("1234.56"), Decimal("1000.05"))),
        reports.ReportRow(("Éric Bélanger", Decimal("0.10"), Decimal("0.05"))),
        reports.ReportRow(("Total", Decimal("1234.66"), Decimal("1000.10")), kind="total"),
    )
    return reports.ReportTable(title="Sample", subtitle="unit test", columns=columns, rows=rows)


def _sample_journal() -> JournalReport:
    """A one-run balanced journal with an employer posting."""
    entry = JournalEntry(
        pay_date=date(2026, 1, 15),
        pay_run_id=7,
        origin="native",
        postings=[
            JournalPosting(account=ACCT_WAGES, debit=Decimal("1000.00")),
            JournalPosting(account=ACCT_FEDERAL_TAX, credit=Decimal("150.00")),
            JournalPosting(account=ACCT_CPP, credit=Decimal("55.00")),
            JournalPosting(account=ACCT_EI, credit=Decimal("16.00")),
            JournalPosting(account=ACCT_NET, credit=Decimal("779.00")),
        ],
        total_debit=Decimal("1000.00"),
        total_credit=Decimal("1000.00"),
    )
    return JournalReport(
        entries=[entry],
        include_employer=True,
        grand_total_debit=Decimal("1000.00"),
        grand_total_credit=Decimal("1000.00"),
    )


# ── CSV ───────────────────────────────────────────────────────────────────────


def test_csv_header_and_plain_money(tmp_path: Path) -> None:
    out = reports.write_csv(_sample_table(), tmp_path / "s.csv")
    with out.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["Name", "Gross", "Net"]
    assert rows[1] == ["Jane Doe", "1234.56", "1000.05"]
    # No thousands separators — the value must re-import cleanly.
    assert "," not in rows[1][1]
    # UTF-8 (with BOM) preserves the accented name.
    assert rows[2][0] == "Éric Bélanger"


def test_csv_reimports_as_decimal(tmp_path: Path) -> None:
    out = reports.write_csv(_sample_table(), tmp_path / "s.csv")
    with out.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert Decimal(rows[1][1]) == Decimal("1234.56")
    assert Decimal(rows[3][1]) == Decimal("1234.66")  # rows[3] is the Total row


# ── XLSX ──────────────────────────────────────────────────────────────────────


def test_xlsx_preserves_exact_decimal_and_format(tmp_path: Path) -> None:
    out = reports.write_xlsx(_sample_table(), tmp_path / "s.xlsx")
    workbook = load_workbook(out)
    sheet = workbook.active
    # Locate the header row (title + subtitle + blank precede it).
    header_row = None
    for row in range(1, 10):
        if sheet.cell(row=row, column=1).value == "Name":
            header_row = row
            break
    assert header_row is not None
    gross = sheet.cell(row=header_row + 1, column=2)
    # Exact value at 2 dp, and a money number format (no float corruption).
    assert Decimal(str(gross.value)) == Decimal("1234.56")
    assert gross.number_format == "#,##0.00"
    small = sheet.cell(row=header_row + 2, column=2)
    assert Decimal(str(small.value)) == Decimal("0.10")


def test_xlsx_title_present(tmp_path: Path) -> None:
    out = reports.write_xlsx(_sample_table(), tmp_path / "s.xlsx")
    sheet = load_workbook(out).active
    assert sheet.cell(row=1, column=1).value == "Sample"


# ── IIF ───────────────────────────────────────────────────────────────────────


def test_iif_structure_and_nets_to_zero(tmp_path: Path) -> None:
    out = reports.write_journal_iif(_sample_journal(), tmp_path / "j.iif")
    lines = out.read_text(encoding="utf-8").splitlines()
    # Header block.
    assert lines[0].startswith("!TRNS\t")
    assert lines[1].startswith("!SPL\t")
    assert lines[2] == "!ENDTRNS"
    # One transaction: TRNS then SPLs then ENDTRNS.
    body = [line for line in lines[3:] if line]
    assert body[0].startswith("TRNS\t")
    assert body[-1] == "ENDTRNS"
    amounts = [
        Decimal(line.split("\t")[5]) for line in body if line.startswith(("TRNS\t", "SPL\t"))
    ]
    assert sum(amounts) == Decimal("0.00")
    # Debit (wages) positive, credit (fed tax) negative.
    assert amounts[0] == Decimal("1000.00")
    assert amounts[1] == Decimal("-150.00")
    # Date in MM/DD/YYYY, TRNSTYPE GENERAL JOURNAL.
    assert body[0].split("\t")[1] == "GENERAL JOURNAL"
    assert body[0].split("\t")[2] == "01/15/2026"


def test_iif_deterministic(tmp_path: Path) -> None:
    a = reports.write_journal_iif(_sample_journal(), tmp_path / "a.iif").read_bytes()
    b = reports.write_journal_iif(_sample_journal(), tmp_path / "b.iif").read_bytes()
    assert a == b


def test_iif_empty_raises(tmp_path: Path) -> None:
    empty = JournalReport(
        entries=[],
        include_employer=True,
        grand_total_debit=Decimal("0"),
        grand_total_credit=Decimal("0"),
    )
    with pytest.raises(ValueError, match="No journal entries"):
        reports.write_journal_iif(empty, tmp_path / "e.iif")


# ── CSV / XLSX / IIF formula-injection neutralisation ─────────────────────────

# Free-text values whose leading character makes a spreadsheet evaluate the cell
# as a formula on open (Excel/LibreOffice) — the CSV/IIF injection vector.
_INJECTION_CASES: list[str] = [
    "=cmd|'/c calc'!A1",
    "@SUM(1+9)*cmd|'/c calc'!A0",
    "-2+3",
    "+1+2",
    "\tvalue",  # leading-tab guard
]


def _injection_table() -> reports.ReportTable:
    """A table whose text column carries injection payloads plus a normal name."""
    columns = (
        reports.ReportColumn("Name"),
        reports.ReportColumn("Gross", is_money=True),
    )
    rows = tuple(reports.ReportRow((name, Decimal("-150.00"))) for name in _INJECTION_CASES)
    rows += (reports.ReportRow(("Jane Doe", Decimal("1000.00"))),)
    return reports.ReportTable(title="Injection", columns=columns, rows=rows)


def test_csv_neutralises_formula_injection(tmp_path: Path) -> None:
    out = reports.write_csv(_injection_table(), tmp_path / "inj.csv")
    with out.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    body = rows[1:]  # drop the header
    for original, row in zip(_INJECTION_CASES, body[:-1], strict=True):
        # Text cell is apostrophe-guarded so the spreadsheet treats it as literal.
        assert row[0] == "'" + original
        assert row[0][0] == "'"
        # The money cell (negative) is NOT prefixed — it stays a parseable number.
        assert row[1] == "-150.00"
        assert Decimal(row[1]) == Decimal("-150.00")
    # A normal name is passed through untouched; its money cell is unchanged.
    assert body[-1][0] == "Jane Doe"
    assert Decimal(body[-1][1]) == Decimal("1000.00")


def test_xlsx_neutralises_formula_injection(tmp_path: Path) -> None:
    """XLSX text cells round-trip as literal strings, never live formula cells.

    Regression test: openpyxl stores an
    ``=``-prefixed string assigned verbatim as a *formula* cell (data type
    ``'f'``) in the saved workbook, so an imported name like
    ``=HYPERLINK(...)`` would auto-evaluate on the recipient's machine.
    """
    payloads = [*_INJECTION_CASES, '=HYPERLINK("http://evil","x")']
    columns = (
        reports.ReportColumn("Name"),
        reports.ReportColumn("Gross", is_money=True),
    )
    rows = tuple(reports.ReportRow((name, Decimal("-150.00"))) for name in payloads)
    rows += (reports.ReportRow(("Jane Doe", Decimal("1000.00"))),)
    table = reports.ReportTable(title="Injection", columns=columns, rows=rows)

    out = reports.write_xlsx(table, tmp_path / "inj.xlsx")
    sheet = load_workbook(out).active
    # Locate the header row (title + blank spacer precede it).
    header_row = None
    for row in range(1, 10):
        if sheet.cell(row=row, column=1).value == "Name":
            header_row = row
            break
    assert header_row is not None

    for offset, original in enumerate(payloads, start=1):
        cell = sheet.cell(row=header_row + offset, column=1)
        # A string cell (data type 's'), apostrophe-guarded exactly like the
        # CSV/IIF writers — NOT a formula cell (data type 'f').
        assert cell.data_type == "s"
        assert cell.value == "'" + original
        # The money cell stays a real number — unprefixed, negative, exact.
        money_cell = sheet.cell(row=header_row + offset, column=2)
        assert money_cell.data_type == "n"
        assert Decimal(str(money_cell.value)) == Decimal("-150.00")

    # A benign name round-trips unchanged as a plain string cell.
    benign = sheet.cell(row=header_row + len(payloads) + 1, column=1)
    assert benign.data_type == "s"
    assert benign.value == "Jane Doe"
    assert Decimal(str(sheet.cell(row=header_row + len(payloads) + 1, column=2).value)) == Decimal(
        "1000.00"
    )


def _injection_journal() -> JournalReport:
    """A balanced one-run journal whose account labels are injection payloads."""
    entry = JournalEntry(
        pay_date=date(2026, 1, 15),
        pay_run_id=9,
        origin="native",
        postings=[
            JournalPosting(account="=cmd|'/c calc'!A1", debit=Decimal("1000.00")),
            JournalPosting(account="@SUM(1+9)*cmd|'/c calc'!A0", credit=Decimal("250.00")),
            JournalPosting(account="-2+3", credit=Decimal("250.00")),
            JournalPosting(account="\tvalue", credit=Decimal("250.00")),
            JournalPosting(account="Payroll Clearing:Net Pay", credit=Decimal("250.00")),
        ],
        total_debit=Decimal("1000.00"),
        total_credit=Decimal("1000.00"),
    )
    return JournalReport(
        entries=[entry],
        include_employer=False,
        grand_total_debit=Decimal("1000.00"),
        grand_total_credit=Decimal("1000.00"),
    )


def test_iif_neutralises_formula_injection(tmp_path: Path) -> None:
    out = reports.write_journal_iif(_injection_journal(), tmp_path / "inj.iif")
    text = out.read_text(encoding="utf-8")
    # Every account-label payload is apostrophe-guarded in the ACCNT column.
    assert "'=cmd|'/c calc'!A1" in text
    assert "'@SUM(1+9)*cmd|'/c calc'!A0" in text
    assert "'-2+3" in text
    assert "'\tvalue" in text  # leading tab guarded (apostrophe now leads)
    # A normal account label is never prefixed.
    assert "Payroll Clearing:Net Pay" in text
    assert "'Payroll Clearing:Net Pay" not in text
    # Money amounts stay plain, parseable numbers — never apostrophe-prefixed,
    # even the signed (credit) ones.
    assert "1000.00" in text
    assert "-250.00" in text
    assert "'1000.00" not in text
    assert "'-250.00" not in text


# ── Trial balance (C3) ────────────────────────────────────────────────────────


def _sample_trial_balance() -> TrialBalanceReport:
    """A small balanced trial balance: one debit account, one credit account."""
    return TrialBalanceReport(
        rows=[
            TrialBalanceRow(account=ACCT_WAGES, debit=Decimal("1000.00"), credit=Decimal("0")),
            TrialBalanceRow(account=ACCT_NET, debit=Decimal("0"), credit=Decimal("1000.00")),
        ],
        total_debit=Decimal("1000.00"),
        total_credit=Decimal("1000.00"),
    )


def test_trial_balance_table_exports_each_table_format(tmp_path: Path) -> None:
    table = reports.trial_balance_table(_sample_trial_balance())
    # A trial balance is a balance summary, not postings — no IIF form.
    assert reports.FORMAT_IIF not in table.formats
    for fmt, ext in [
        (reports.FORMAT_CSV, ".csv"),
        (reports.FORMAT_XLSX, ".xlsx"),
        (reports.FORMAT_PDF, ".pdf"),
    ]:
        path = reports.write_report(table, fmt, tmp_path / f"tb{ext}")
        assert path.exists() and path.stat().st_size > 0


def test_trial_balance_table_csv_balances(tmp_path: Path) -> None:
    table = reports.trial_balance_table(_sample_trial_balance())
    out = reports.write_csv(table, tmp_path / "tb.csv")
    with out.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == ["Account", "Debit", "Credit"]
    # The grand-total row must balance (ΣDebit == ΣCredit), plain decimals.
    total_row = rows[-1]
    assert total_row[0] == "Total"
    assert Decimal(total_row[1]) == Decimal(total_row[2]) == Decimal("1000.00")


# ── PDF ───────────────────────────────────────────────────────────────────────


def test_pdf_writes_valid_file(tmp_path: Path) -> None:
    out = reports.write_pdf(_sample_table(), tmp_path / "s.pdf")
    data = out.read_bytes()
    assert data[:4] == b"%PDF"
    assert len(data) > 500


# ── Uniform dispatch guard ────────────────────────────────────────────────────


def test_write_report_rejects_inapplicable_format(tmp_path: Path) -> None:
    table = _sample_table()  # default TABLE_FORMATS — no IIF
    assert reports.FORMAT_IIF not in table.formats
    with pytest.raises(ValueError, match="not available"):
        reports.write_report(table, reports.FORMAT_IIF, tmp_path / "x.iif")


def test_write_report_dispatches_each_format(tmp_path: Path) -> None:
    table = reports.journal_table(_sample_journal())
    assert reports.FORMAT_IIF in table.formats
    for fmt, ext in [
        (reports.FORMAT_CSV, ".csv"),
        (reports.FORMAT_XLSX, ".xlsx"),
        (reports.FORMAT_PDF, ".pdf"),
        (reports.FORMAT_IIF, ".iif"),
    ]:
        path = reports.write_report(table, fmt, tmp_path / f"out{ext}")
        assert path.exists() and path.stat().st_size > 0
