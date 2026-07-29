# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Generic CSV importer for historical/imported pay lines.

Parses the documented Payette import template — a plain CSV with one row per
employee per pay date — into :class:`~payette.models.imports.ImportedLineInput`
values. Parsing is **pure** (no database access): the caller supplies a mapping
of employee identifier → employee id so an unknown identifier is reported as a
row error rather than raising. Every rejected row is collected as a
:class:`~payette.models.imports.RowError` with its 1-based file line number, so
the UI can show a complete error report and the operator can fix the file and
retry ("a bad row fails with its line number identified").

Template columns (in order)
---------------------------
``employee, pay_date, gross, federal_tax, provincial_tax, cpp, cpp2, ei, rpp,
union_dues, other, net``

* ``employee`` — the employee *number* (matches ``employee.employee_number``).
* ``pay_date`` — ISO ``YYYY-MM-DD``.
* the remaining columns are monetary amounts (canonical decimal strings). ``net``
  must equal ``gross - Σ deductions`` (there is no bonus column in the generic
  template; bonus is available through manual entry).

Header names are matched case-insensitively and tolerate spaces in place of
underscores (``"Federal Tax"`` == ``federal_tax``).
"""

from __future__ import annotations

import csv
from datetime import date
from pathlib import Path

from pydantic import ValidationError

from payette.models.imports import ImportedLineInput, ParseResult, RowError

# The canonical template columns, in order. ``other`` maps to the model's
# ``other_deductions`` field; every other column shares the model field name.
TEMPLATE_COLUMNS: tuple[str, ...] = (
    "employee",
    "pay_date",
    "gross",
    "federal_tax",
    "provincial_tax",
    "cpp",
    "cpp2",
    "ei",
    "rpp",
    "union_dues",
    "other",
    "net",
)

# The monetary template columns and the model field each maps to.
_MONEY_COLUMN_TO_FIELD: dict[str, str] = {
    "gross": "gross",
    "federal_tax": "federal_tax",
    "provincial_tax": "provincial_tax",
    "cpp": "cpp",
    "cpp2": "cpp2",
    "ei": "ei",
    "rpp": "rpp",
    "union_dues": "union_dues",
    "other": "other_deductions",
    "net": "net",
}


def _normalize_header(name: str) -> str:
    """Canonicalise a header cell: lowercase, trim, spaces → underscores."""
    return name.strip().lower().replace(" ", "_")


def write_template(path: Path | str) -> None:
    """Write a blank CSV with just the template header row.

    Gives the operator a correctly-headed starting file to fill in (the UI can
    offer this via *Download template…*).

    Args:
        path: Destination path for the template file.
    """
    with Path(path).open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerow(TEMPLATE_COLUMNS)


def parse_csv(
    path: Path | str,
    employee_ids_by_number: dict[str, int],
) -> ParseResult:
    """Parse the CSV at ``path`` into imported lines, collecting per-row errors.

    Args:
        path: The CSV file to parse.
        employee_ids_by_number: Mapping of ``employee_number`` → employee id used
            to resolve the ``employee`` column. An identifier absent from the
            mapping yields a row error (no database lookup happens here).

    Returns:
        A :class:`ParseResult` with the successfully parsed
        :class:`ImportedLineInput` rows and one
        :class:`~payette.models.imports.RowError` per rejected row. A missing or
        malformed header produces a single row-1 error and no lines.
    """
    lines: list[ImportedLineInput] = []
    errors: list[RowError] = []

    with Path(path).open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return ParseResult(lines=[], errors=[RowError(row_number=1, message="File is empty")])

        normalized = [_normalize_header(cell) for cell in header]
        missing = [col for col in TEMPLATE_COLUMNS if col not in normalized]
        if missing:
            return ParseResult(
                lines=[],
                errors=[
                    RowError(
                        row_number=1,
                        message=f"Missing required column(s): {', '.join(missing)}",
                    )
                ],
            )
        index_of = {col: normalized.index(col) for col in TEMPLATE_COLUMNS}

        # Data rows start at file line 2 (the header is line 1).
        for offset, row in enumerate(reader, start=2):
            line_or_error = _parse_row(row, offset, index_of, employee_ids_by_number)
            if isinstance(line_or_error, RowError):
                errors.append(line_or_error)
            else:
                lines.append(line_or_error)

    return ParseResult(lines=lines, errors=errors)


def _parse_row(
    row: list[str],
    row_number: int,
    index_of: dict[str, int],
    employee_ids_by_number: dict[str, int],
) -> ImportedLineInput | RowError:
    """Parse one data row into a line, or a :class:`RowError` describing why not."""
    # A short row is a structural error. Guard against the *highest column index
    # actually referenced* (the header may carry extra/reordered columns, so a
    # required field can sit beyond ``len(TEMPLATE_COLUMNS)``); comparing against
    # the column count alone would let ``row[index]`` raise ``IndexError``.
    if len(row) <= max(index_of.values()):
        return RowError(row_number=row_number, message="Row has fewer columns than the header")

    identifier = row[index_of["employee"]].strip()
    if not identifier:
        return RowError(row_number=row_number, message="Employee identifier is blank")
    employee_id = employee_ids_by_number.get(identifier)
    if employee_id is None:
        return RowError(
            row_number=row_number,
            message=f"Unknown employee identifier {identifier!r}",
        )

    pay_date_text = row[index_of["pay_date"]].strip()
    try:
        pay_date = date.fromisoformat(pay_date_text)
    except ValueError:
        return RowError(
            row_number=row_number,
            message=f"Invalid pay date {pay_date_text!r} (expected YYYY-MM-DD)",
        )

    money: dict[str, str] = {
        field: row[index_of[column]].strip() for column, field in _MONEY_COLUMN_TO_FIELD.items()
    }

    # model_validate takes a plain mapping so the money strings are coerced to
    # Decimal by the model's validators (never via float).
    try:
        return ImportedLineInput.model_validate(
            {"employee_id": employee_id, "pay_date": pay_date, **money}
        )
    except ValidationError as exc:
        return RowError(row_number=row_number, message=_first_error_message(exc))


def _first_error_message(exc: ValidationError) -> str:
    """Render the first validation failure as a short, value-free message."""
    first = exc.errors()[0]
    location = ".".join(str(part) for part in first["loc"]) or "(row)"
    return f"{location}: {first['msg']}"
