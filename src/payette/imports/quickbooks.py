# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""QuickBooks payroll-export parser for imported pay lines.

Parses the **QuickBooks Online "Journal" report** exported to ``.xlsx`` — the
real sample layout captured from a live QuickBooks export — into
:class:`~payette.models.imports.ImportedLineInput` values.

Journal layout (one "Paycheque" per employee per pay date)
----------------------------------------------------------
The report groups each paycheque into a block of rows under a fixed header
(``Date, Transaction Type, #, Name, Memo/Description, Account, Debit, Credit``).
For one paycheque the block is::

    Paycheque  Molly Cameron  Pay Period ...  Main Account COH       (Credit  net 354.56)
                             Payroll Expenses:Wages                  (Debit  gross 400.00)
                             Payroll Liabilities:Federal Taxes       (Credit  lump  45.44)
                             balance row                             (Debit 400 Credit 400)

* the **header row** (the one carrying ``Transaction Type = "Paycheque"``) holds
  the employee ``Name``, the ``Pay Period`` memo, and the **net** as its credit;
* the ``…:Wages`` line's debit is the **gross**;
* ``net = gross - total withholding``. The Journal report does **not** break the
  withholding into CPP / CPP2 / EI / provincial tax, so this parser emits **draft**
  lines with the whole lump in ``federal_tax`` (``= gross - net``); the operator
  splits it in the completion editor before finalizing.

Parsing is pure (no database): the caller supplies ``employee_ids_by_name`` so an
unmatched employee is reported as a
:class:`~payette.models.imports.RowError`, not raised.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook
from pydantic import ValidationError

from payette.models.imports import ImportedLineInput, ParseResult, RowError

# The header cell that anchors the data columns, and the transaction type that
# marks the first row of a paycheque block.
_HEADER_ANCHOR = "account"
_PAYCHEQUE_TYPE = "paycheque"

# Substring identifying the gross-pay expense account (QuickBooks Online Canadian
# payroll default chart of accounts: "Payroll Expenses:Wages").
_WAGES_ACCOUNT = "wages"

# "Pay Period: MM/DD/YYYY-MM/DD/YYYY" in the header row's memo.
_PAY_PERIOD_RE = re.compile(
    r"Pay Period:\s*(\d{2}/\d{2}/\d{4})\s*-\s*(\d{2}/\d{2}/\d{4})", re.IGNORECASE
)

# Resource-exhaustion guards for a hostile/oversized spreadsheet: even in
# read-only mode every row is materialised, so cap both the file
# size and the row count and refuse anything larger. A real QuickBooks Journal
# export for a small employer is far under these bounds.
_MAX_XLSX_BYTES = 25 * 1024 * 1024  # 25 MB
_MAX_XLSX_ROWS = 100_000


def _cell_to_decimal(value: object) -> Decimal | None:
    """Convert a numeric xlsx cell to :class:`~decimal.Decimal`, or ``None``.

    openpyxl yields cached numbers as ``int``/``float``; going through ``str``
    preserves the currency value the export wrote (a 2-decimal amount round-trips
    exactly) without ever binding a raw ``float`` into money math.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):  # guard: bool is an int subclass
        return None
    if isinstance(value, int | float):
        return Decimal(str(value))
    return Decimal(str(value).strip())


def _parse_mmddyyyy(text: str) -> date:
    """Parse a ``MM/DD/YYYY`` date (the Journal memo's format)."""
    month, day, year = (int(part) for part in text.split("/"))
    return date(year, month, day)


class _Block:
    """Accumulator for one in-progress paycheque block."""

    def __init__(self, row_number: int) -> None:
        self.row_number = row_number
        self.name: str | None = None
        self.pay_date: date | None = None
        self.period_start: date | None = None
        self.period_end: date | None = None
        self.net: Decimal | None = None
        self.gross: Decimal | None = None


def parse_journal_xlsx(
    path: Path | str,
    employee_ids_by_name: dict[str, int],
    ambiguous_names: set[str] | None = None,
) -> ParseResult:
    """Parse a QuickBooks Journal ``.xlsx`` into imported (draft) lines.

    Args:
        path: The exported Journal ``.xlsx`` file.
        employee_ids_by_name: Mapping of lower-cased employee full name →
            employee id, used to resolve the ``Name`` column. A name absent from
            the mapping yields a row error.
        ambiguous_names: Lower-cased full names shared by more than one active
            employee. The Journal export carries no unique key, so a paycheque for
            such a name is reported as a row error rather than misattributed —
            the operator resolves it by CSV import (employee number) or by making
            the names unique. Names here must be excluded from
            ``employee_ids_by_name`` so they cannot also resolve.

    Returns:
        A :class:`ParseResult`. Each parsed line carries the whole withholding in
        ``federal_tax`` (a draft to be split before finalizing). Blocks that are
        malformed (no wages/net, unknown or ambiguous employee) become
        :class:`~payette.models.imports.RowError` entries keyed by the block's
        header-row number.
    """
    ambiguous = ambiguous_names or set()
    source = Path(path)
    size = source.stat().st_size
    if size > _MAX_XLSX_BYTES:
        raise ValueError(
            f"Spreadsheet is too large to import ({size / 1_048_576:.1f} MB; "
            f"limit {_MAX_XLSX_BYTES // 1_048_576} MB). Export a smaller Journal report."
        )
    workbook = load_workbook(source, read_only=True, data_only=True)
    try:
        worksheet = workbook.active
        rows: list[tuple[object, ...]] = []
        for row in worksheet.iter_rows(values_only=True):
            rows.append(row)
            if len(rows) > _MAX_XLSX_ROWS:
                raise ValueError(
                    f"Spreadsheet has more than {_MAX_XLSX_ROWS:,} rows; refusing to import a "
                    "file this large. Export a smaller Journal report."
                )
    finally:
        workbook.close()

    columns = _locate_columns(rows)
    if columns is None:
        return ParseResult(
            lines=[],
            errors=[
                RowError(
                    row_number=1,
                    message="Not a QuickBooks Journal report (no header row)",
                )
            ],
        )
    header_row_number, col = columns

    lines: list[ImportedLineInput] = []
    errors: list[RowError] = []
    block: _Block | None = None

    def close(current: _Block | None) -> None:
        if current is None:
            return
        result = _finalize_block(current, employee_ids_by_name, ambiguous)
        (errors if isinstance(result, RowError) else lines).append(result)  # type: ignore[arg-type]

    for offset, raw in enumerate(rows[header_row_number:], start=header_row_number + 1):
        ttype = _text(raw, col["type"])
        if ttype and _PAYCHEQUE_TYPE in ttype.lower():
            # A new paycheque block starts; close the previous one.
            close(block)
            block = _start_block(raw, col, offset)
            continue
        if block is None:
            continue  # rows before the first paycheque / between blocks
        account = _text(raw, col["account"])
        if account and _WAGES_ACCOUNT in account.lower():
            block.gross = _cell_to_decimal(_get(raw, col["debit"]))

    close(block)
    return ParseResult(lines=lines, errors=errors)


def _locate_columns(
    rows: list[tuple[object, ...]],
) -> tuple[int, dict[str, int]] | None:
    """Find the header row and map logical column names to 0-based indices."""
    wanted = {
        "date": "date",
        "type": "transaction type",
        "name": "name",
        "memo": "memo",
        "account": "account",
        "debit": "debit",
        "credit": "credit",
    }
    for index, raw in enumerate(rows):
        cells = [str(cell).strip().lower() if cell is not None else "" for cell in raw]
        if _HEADER_ANCHOR not in cells:
            continue
        col: dict[str, int] = {}
        for key, needle in wanted.items():
            position = next((i for i, text in enumerate(cells) if needle in text), None)
            if position is None:
                break
            col[key] = position
        if len(col) == len(wanted):
            return index, col
    return None


def _start_block(raw: tuple[object, ...], col: dict[str, int], row_number: int) -> _Block:
    """Begin a paycheque block from its header row (name, date, period, net)."""
    block = _Block(row_number)
    block.name = _text(raw, col["name"])
    block.net = _cell_to_decimal(_get(raw, col["credit"]))
    memo = _text(raw, col["memo"]) or ""
    match = _PAY_PERIOD_RE.search(memo)
    if match:
        block.period_start = _parse_mmddyyyy(match.group(1))
        block.period_end = _parse_mmddyyyy(match.group(2))
        # The pay date is the day wages are paid; the export dates the block by it.
    date_text = _text(raw, col["date"])
    block.pay_date = _try_slash_date(date_text)
    return block


def _finalize_block(
    block: _Block, employee_ids_by_name: dict[str, int], ambiguous_names: set[str]
) -> ImportedLineInput | RowError:
    """Turn a completed block into an imported draft line, or a row error."""
    if not block.name:
        return RowError(row_number=block.row_number, message="Paycheque has no employee name")
    name_key = block.name.strip().lower()
    if name_key in ambiguous_names:
        return RowError(
            row_number=block.row_number,
            message=(
                f"Employee name {block.name!r} matches more than one employee; "
                "import by CSV (employee number) or make the names unique"
            ),
        )
    employee_id = employee_ids_by_name.get(name_key)
    if employee_id is None:
        return RowError(
            row_number=block.row_number,
            message=f"Unknown employee {block.name!r}",
        )
    if block.pay_date is None:
        return RowError(row_number=block.row_number, message="Paycheque has no valid date")
    if block.gross is None:
        return RowError(row_number=block.row_number, message="Paycheque has no wages (gross) line")
    if block.net is None:
        return RowError(row_number=block.row_number, message="Paycheque has no net amount")

    # The Journal report carries no CPP/EI/tax split: the whole withholding is a
    # single lump (gross - net), parked in federal_tax for the operator to split.
    lump = block.gross - block.net
    try:
        return ImportedLineInput(
            employee_id=employee_id,
            pay_date=block.pay_date,
            period_start=block.period_start,
            period_end=block.period_end,
            gross=block.gross,
            federal_tax=lump,
            net=block.net,
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        return RowError(row_number=block.row_number, message=first["msg"])


def _get(raw: tuple[object, ...], index: int) -> object:
    """Return the cell at ``index``, or ``None`` if the row is short."""
    return raw[index] if index < len(raw) else None


def _text(raw: tuple[object, ...], index: int) -> str | None:
    """Return a trimmed string cell at ``index``, or ``None`` when blank."""
    value = _get(raw, index)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _try_slash_date(text: str | None) -> date | None:
    """Parse a ``MM/DD/YYYY`` date cell, or ``None`` if absent/malformed."""
    if not text:
        return None
    try:
        return _parse_mmddyyyy(text)
    except (ValueError, IndexError):
        return None
