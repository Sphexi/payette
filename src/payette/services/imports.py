# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Historical / imported-entry persistence and batch lifecycle.

Owns the ``imported`` pay-entry path: turning transcribed
:class:`~payette.models.imports.ImportedLineInput` figures (from manual entry, a
generic CSV, or the QuickBooks parser) into ``imported`` ``pay_run``/``pay_line``
rows, grouped under an :class:`~payette.models.imports.ImportBatch` for
provenance and **reversal as a unit**.

Design notes
------------
* **Transcribe, not recompute.** The engine is never invoked here; the
  figures are stored exactly as supplied. Each line's net-reconciliation
  invariant is guaranteed by :class:`ImportedLineInput` and re-checked at
  finalize as a defensive guard.
* **Imported runs pin no edition** and reference their batch (schema CHECK); they
  are excluded from the remittance tracker by default and feed YTD/T4
  once **finalized** (see :func:`payette.services.payruns.ytd_totals`).
* **Draft vs finalized.** Manual/CSV imports create finalized runs directly
  (their lines are complete). The QuickBooks Journal export carries no
  CPP/CPP2/EI/provincial split, so its import lands as a **draft** batch the
  operator completes (:func:`replace_draft_batch_lines`) and then
  :func:`finalize_batch`.
* **Per tax year.** ``import_batch.tax_year`` is a single year; a set of lines
  spanning years is split into one batch per year (:func:`create_import_batches`).
* **Money as Decimal / TEXT** — pay-line persistence reuses
  :func:`payette.services.payruns.insert_pay_line`, the single source of truth for
  the canonical decimal-TEXT serialization.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from payette.db import connect, execute, fetch_all, fetch_one
from payette.logging import get_logger
from payette.models.employee import Employee
from payette.models.imports import ImportBatch, ImportedLineInput
from payette.models.payrun import PayLine
from payette.services.employee_service import EMPLOYEE_COLUMNS
from payette.services.payruns import insert_pay_line, reconciled_net

_logger = get_logger("payette.services.imports")


# ── Errors ────────────────────────────────────────────────────────────────────


class ImportServiceError(Exception):
    """Base class for import-service errors."""


class ImportBatchNotFoundError(ImportServiceError):
    """Raised when a referenced import batch does not exist."""


class UnknownEmployeeError(ImportServiceError):
    """Raised when an imported line references an employee id not in the database."""


class EmptyBatchError(ImportServiceError):
    """Raised when an import is attempted with no lines."""


class MixedTaxYearError(ImportServiceError):
    """Raised when a single-year batch is given lines from another tax year."""


class BatchNotDraftError(ImportServiceError):
    """Raised when editing/replacing a batch that has finalized runs."""


class LineReconciliationError(ImportServiceError):
    """Raised when a stored imported line's net does not reconcile (a defensive guard)."""


# ── Views ─────────────────────────────────────────────────────────────────────


class BatchLine(BaseModel):
    """One imported line together with its run's period (completion-editor view).

    Carries enough of the owning run for the completion editor to rewrite the
    batch (:func:`replace_draft_batch_lines`) without losing the original pay
    period — the QuickBooks memo supplies real period bounds that must survive a
    re-split.

    Attributes:
        pay_date: The pay date of the line's imported run.
        period_start: First day of the run's pay period.
        period_end: Last day of the run's pay period.
        pay_period: The run's pay-period frequency (periods/year).
        line: The stored :class:`~payette.models.payrun.PayLine`.
    """

    model_config = ConfigDict(frozen=True)

    pay_date: date
    period_start: date
    period_end: date
    pay_period: int
    line: PayLine


# ── Column projections ────────────────────────────────────────────────────────

_BATCH_COLUMNS = "id, source, tax_year, imported_at, row_count, notes"
_PAY_LINE_COLUMNS = (
    "id, pay_run_id, employee_id, origin, gross, bonus, federal_tax, provincial_tax, "
    "cpp, cpp2, ei, rpp, group_rrsp, union_dues, charitable_donations, other_deductions, "
    "net, employer_cpp, employer_cpp2, employer_ei, td1_federal_claim_code, "
    "td1_provincial_claim_code, province_of_employment, cpp_pensionable_earnings, "
    "ei_insurable_earnings"
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _employees_by_id(conn: sqlite3.Connection) -> dict[int, Employee]:
    """Return all employees keyed by id (for snapshot lookup during import)."""
    rows = fetch_all(conn, f"SELECT {EMPLOYEE_COLUMNS} FROM employee")
    employees: dict[int, Employee] = {}
    for row in rows:
        employee = Employee.from_row(row)
        if employee.id is not None:
            employees[employee.id] = employee
    return employees


def _resolve_period(line: ImportedLineInput, employee: Employee) -> tuple[int, date, date]:
    """Resolve a line's (pay_period, period_start, period_end) for its run.

    Falls back to the employee's configured frequency and to the pay date for any
    period bound the source did not supply (the generic CSV template carries no
    period; the QuickBooks memo and manual form do).
    """
    pay_period = line.pay_period if line.pay_period is not None else employee.pay_period
    period_start = line.period_start if line.period_start is not None else line.pay_date
    period_end = line.period_end if line.period_end is not None else line.pay_date
    return pay_period, period_start, period_end


def _to_pay_line(run_id: int, line: ImportedLineInput, employee: Employee) -> PayLine:
    """Build an imported :class:`PayLine`, snapshotting the employee's TD1/province.

    Employer-side amounts stay zero: they are derived in the remittance path,
    and imported entries are excluded from remittances by default.
    """
    return PayLine(
        pay_run_id=run_id,
        employee_id=line.employee_id,
        origin="imported",
        gross=line.gross,
        bonus=line.bonus,
        federal_tax=line.federal_tax,
        provincial_tax=line.provincial_tax,
        cpp=line.cpp,
        cpp2=line.cpp2,
        ei=line.ei,
        rpp=line.rpp,
        group_rrsp=line.group_rrsp,
        union_dues=line.union_dues,
        charitable_donations=line.charitable_donations,
        other_deductions=line.other_deductions,
        net=line.net,
        employer_cpp=Decimal("0"),
        employer_cpp2=Decimal("0"),
        employer_ei=Decimal("0"),
        td1_federal_claim_code=employee.td1_federal_claim_code,
        td1_provincial_claim_code=employee.td1_provincial_claim_code,
        province_of_employment=employee.province_of_employment,
        cpp_pensionable_earnings=line.cpp_pensionable_earnings,
        ei_insurable_earnings=line.ei_insurable_earnings,
    )


def _insert_runs_and_lines(
    conn: sqlite3.Connection,
    *,
    batch_id: int,
    lines: list[ImportedLineInput],
    employees: dict[int, Employee],
    finalized: bool,
) -> None:
    """Group ``lines`` into imported runs and persist them under ``batch_id``.

    Lines are grouped into one ``pay_run`` per distinct
    ``(pay_date, period_start, period_end, pay_period)``. Runs are ``imported``,
    pin no edition, and carry ``import_batch_id = batch_id``. Must run inside an
    open transaction. Raises :class:`UnknownEmployeeError` for a line whose
    employee is not present.
    """
    status = "finalized" if finalized else "draft"
    created_at = datetime.now(UTC).isoformat()

    groups: dict[tuple[date, date, date, int], list[tuple[ImportedLineInput, Employee]]] = {}
    for line in lines:
        employee = employees.get(line.employee_id)
        if employee is None:
            raise UnknownEmployeeError(f"No employee with id {line.employee_id}")
        pay_period, period_start, period_end = _resolve_period(line, employee)
        key = (line.pay_date, period_start, period_end, pay_period)
        groups.setdefault(key, []).append((line, employee))

    for (pay_date, period_start, period_end, pay_period), members in groups.items():
        cursor = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, edition_id, "
            " origin, import_batch_id, status, created_at) "
            "VALUES (?, ?, ?, ?, NULL, 'imported', ?, ?, ?)",
            (
                pay_date.isoformat(),
                period_start.isoformat(),
                period_end.isoformat(),
                pay_period,
                batch_id,
                status,
                created_at,
            ),
        )
        run_id = cursor.lastrowid
        if run_id is None:  # pragma: no cover - internal invariant
            raise ImportServiceError("pay_run row vanished immediately after insert")
        for line, employee in members:
            insert_pay_line(conn, _to_pay_line(run_id, line, employee))


def _get_batch_conn(conn: sqlite3.Connection, batch_id: int) -> ImportBatch | None:
    """Return one import batch using an open connection, or ``None``."""
    row = fetch_one(conn, f"SELECT {_BATCH_COLUMNS} FROM import_batch WHERE id = ?", (batch_id,))
    return None if row is None else ImportBatch.from_row(row)


# ── Public API ────────────────────────────────────────────────────────────────


def manual_net(gross: Decimal, bonus: Decimal, deductions: Decimal) -> Decimal:
    """Return an imported line's net: ``gross + bonus - deductions``.

    The single money computation for the manual-entry form's live Net cell and its
    saved line, kept in the service layer so the UI stays thin. Purely
    functional — no I/O; all values are :class:`~decimal.Decimal`.

    Args:
        gross: Base gross remuneration for the period.
        bonus: Non-periodic (bonus/retroactive) payment this period.
        deductions: The sum of every deduction that reduces net (income tax,
            CPP/CPP2/EI, RPP, union dues, charitable donations, other).

    Returns:
        The line's net pay.
    """
    return gross + bonus - deductions


def create_import_batch(
    *,
    source: str,
    tax_year: int,
    lines: list[ImportedLineInput],
    notes: str | None = None,
    finalize: bool = True,
    db_path: Path | str | None = None,
) -> ImportBatch:
    """Create one import batch of ``lines``, all in ``tax_year``.

    Args:
        source: ``"manual"``, ``"csv"``, or ``"quickbooks"``.
        tax_year: The calendar year every line must belong to.
        lines: The transcribed imported lines (already net-reconciled).
        notes: Optional provenance note (e.g. the source filename).
        finalize: When ``True`` (default), the created runs are finalized and
            immediately feed YTD/T4; when ``False`` they are drafts to complete
            first (the QuickBooks split flow).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The created :class:`ImportBatch` with its id and row count.

    Raises:
        EmptyBatchError: If ``lines`` is empty.
        MixedTaxYearError: If any line's pay-date year is not ``tax_year``.
        UnknownEmployeeError: If a line references an absent employee.
    """
    if not lines:
        raise EmptyBatchError("An import batch must contain at least one line")
    off_year = [line for line in lines if line.pay_date.year != tax_year]
    if off_year:
        raise MixedTaxYearError(
            f"{len(off_year)} line(s) are not in tax year {tax_year}; "
            "split the import by year (see create_import_batches)"
        )

    imported_at = datetime.now(UTC).isoformat()
    with connect(db_path) as conn:
        employees = _employees_by_id(conn)
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO import_batch (source, tax_year, imported_at, row_count, notes) "
                "VALUES (?, ?, ?, ?, ?)",
                (source, tax_year, imported_at, len(lines), notes),
            )
            batch_id = cursor.lastrowid
            if batch_id is None:  # pragma: no cover - internal invariant
                raise ImportServiceError("import_batch row vanished immediately after insert")
            _insert_runs_and_lines(
                conn,
                batch_id=batch_id,
                lines=lines,
                employees=employees,
                finalized=finalize,
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info(
        "import_batch_created",
        batch_id=batch_id,
        source=source,
        tax_year=tax_year,
        row_count=len(lines),
        finalized=finalize,
    )
    batch = get_import_batch(batch_id, db_path=db_path)
    if batch is None:  # pragma: no cover - internal invariant
        raise ImportServiceError("import_batch vanished immediately after creation")
    return batch


def create_import_batches(
    *,
    source: str,
    lines: list[ImportedLineInput],
    notes: str | None = None,
    finalize: bool = True,
    db_path: Path | str | None = None,
) -> list[ImportBatch]:
    """Create one import batch per tax year present in ``lines``.

    Splits ``lines`` by pay-date year and calls :func:`create_import_batch` for
    each, so a multi-year export (e.g. the QuickBooks Journal spanning several
    years) yields one clean, independently reversible batch per year.

    Args:
        source: ``"manual"``, ``"csv"``, or ``"quickbooks"``.
        lines: The transcribed imported lines across any number of years.
        notes: Optional provenance note applied to every created batch.
        finalize: Whether the created runs are finalized (see
            :func:`create_import_batch`).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The created batches, ordered by tax year.

    Raises:
        EmptyBatchError: If ``lines`` is empty.
        UnknownEmployeeError: If a line references an absent employee.
    """
    if not lines:
        raise EmptyBatchError("An import must contain at least one line")
    by_year: dict[int, list[ImportedLineInput]] = {}
    for line in lines:
        by_year.setdefault(line.pay_date.year, []).append(line)

    return [
        create_import_batch(
            source=source,
            tax_year=year,
            lines=by_year[year],
            notes=notes,
            finalize=finalize,
            db_path=db_path,
        )
        for year in sorted(by_year)
    ]


def list_import_batches(*, db_path: Path | str | None = None) -> list[ImportBatch]:
    """Return all import batches, most recently imported first."""
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_BATCH_COLUMNS} FROM import_batch ORDER BY imported_at DESC, id DESC",
        )
    return [ImportBatch.from_row(row) for row in rows]


def get_import_batch(batch_id: int, *, db_path: Path | str | None = None) -> ImportBatch | None:
    """Return the import batch with ``batch_id``, or ``None`` if not present."""
    with connect(db_path) as conn:
        return _get_batch_conn(conn, batch_id)


def batch_status(batch_id: int, *, db_path: Path | str | None = None) -> str:
    """Return a batch's overall run status for display.

    Args:
        batch_id: The batch to inspect.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        ``"finalized"`` (all runs finalized), ``"draft"`` (all runs draft),
        ``"mixed"`` (a mix — e.g. partly completed), or ``"empty"`` (no runs).
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            "SELECT DISTINCT status FROM pay_run WHERE import_batch_id = ?",
            (batch_id,),
        )
    statuses = {str(row["status"]) for row in rows}
    if not statuses:
        return "empty"
    if statuses == {"finalized"}:
        return "finalized"
    if statuses == {"draft"}:
        return "draft"
    return "mixed"


def get_batch_lines(batch_id: int, *, db_path: Path | str | None = None) -> list[BatchLine]:
    """Return a batch's imported lines with each line's pay date (editor view).

    Ordered by pay date then line id, so the completion editor lists a batch's
    lines in a stable, chronological order.

    Args:
        batch_id: The batch whose lines to return.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The batch's :class:`BatchLine` rows (empty if the batch has none).
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            "SELECT pr.pay_date AS pay_date, pr.period_start AS period_start, "
            "pr.period_end AS period_end, pr.pay_period AS pay_period, "
            f"{_prefixed('pl', _PAY_LINE_COLUMNS)} "
            "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
            "WHERE pr.import_batch_id = ? ORDER BY pr.pay_date ASC, pl.id ASC",
            (batch_id,),
        )
    result: list[BatchLine] = []
    for row in rows:
        mapping = dict(row)
        pay_date = date.fromisoformat(str(mapping.pop("pay_date")))
        period_start = date.fromisoformat(str(mapping.pop("period_start")))
        period_end = date.fromisoformat(str(mapping.pop("period_end")))
        pay_period = int(mapping.pop("pay_period"))
        result.append(
            BatchLine(
                pay_date=pay_date,
                period_start=period_start,
                period_end=period_end,
                pay_period=pay_period,
                line=PayLine.from_row(mapping),  # type: ignore[arg-type]
            )
        )
    return result


def replace_draft_batch_lines(
    batch_id: int,
    lines: list[ImportedLineInput],
    *,
    db_path: Path | str | None = None,
) -> ImportBatch:
    """Replace a **draft** batch's runs/lines with ``lines`` (the QB split editor).

    The completion flow for a QuickBooks import: the operator re-splits the lumped
    withholding into CPP/CPP2/EI/tax and saves. The batch's existing (draft) runs
    and lines are deleted and rebuilt from ``lines`` (still draft); the batch id
    and provenance are preserved. Refuses if any of the batch's runs are already
    finalized.

    Args:
        batch_id: The draft batch to rewrite.
        lines: The corrected imported lines (already net-reconciled).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The updated :class:`ImportBatch` (row count refreshed).

    Raises:
        ImportBatchNotFoundError: If the batch does not exist.
        BatchNotDraftError: If any of the batch's runs are finalized.
        EmptyBatchError: If ``lines`` is empty.
        UnknownEmployeeError: If a line references an absent employee.
    """
    if not lines:
        raise EmptyBatchError("A batch must retain at least one line")

    with connect(db_path) as conn:
        batch = _get_batch_conn(conn, batch_id)
        if batch is None:
            raise ImportBatchNotFoundError(f"No import batch with id {batch_id}")
        if _has_finalized_run(conn, batch_id):
            raise BatchNotDraftError(
                f"Import batch {batch_id} has finalized runs and cannot be edited"
            )
        employees = _employees_by_id(conn)

        conn.execute("BEGIN")
        try:
            execute(conn, "DELETE FROM pay_run WHERE import_batch_id = ?", (batch_id,))
            _insert_runs_and_lines(
                conn,
                batch_id=batch_id,
                lines=lines,
                employees=employees,
                finalized=False,
            )
            execute(
                conn,
                "UPDATE import_batch SET row_count = ? WHERE id = ?",
                (len(lines), batch_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("import_batch_lines_replaced", batch_id=batch_id, row_count=len(lines))
    updated = get_import_batch(batch_id, db_path=db_path)
    if updated is None:  # pragma: no cover - internal invariant
        raise ImportServiceError("import_batch vanished immediately after edit")
    return updated


def finalize_batch(batch_id: int, *, db_path: Path | str | None = None) -> None:
    """Finalize every draft run in a batch so it feeds YTD/T4.

    Validates each imported line's net reconciliation (a defensive guard) before locking
    the batch's draft runs. Finalized imported runs — unlike native ones — are
    not subject to the one-per-pay-date rule.

    Args:
        batch_id: The batch to finalize.
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ImportBatchNotFoundError: If the batch does not exist.
        LineReconciliationError: If any stored line fails net reconciliation.
    """
    with connect(db_path) as conn:
        batch = _get_batch_conn(conn, batch_id)
        if batch is None:
            raise ImportBatchNotFoundError(f"No import batch with id {batch_id}")

        rows = fetch_all(
            conn,
            f"SELECT {_prefixed('pl', _PAY_LINE_COLUMNS)} "
            "FROM pay_line pl JOIN pay_run pr ON pl.pay_run_id = pr.id "
            "WHERE pr.import_batch_id = ? AND pr.status = 'draft'",
            (batch_id,),
        )
        for row in rows:
            _guard_reconciles(PayLine.from_row(row))

        conn.execute("BEGIN")
        try:
            execute(
                conn,
                "UPDATE pay_run SET status = 'finalized' "
                "WHERE import_batch_id = ? AND status = 'draft'",
                (batch_id,),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("import_batch_finalized", batch_id=batch_id)


def reverse_batch(batch_id: int, *, db_path: Path | str | None = None) -> None:
    """Reverse (delete) an import batch and all its runs/lines.

    Deleting the batch's ``pay_run`` rows cascades to their ``pay_line`` rows;
    the ``import_batch`` row is then removed. Backs the "reversible by batch"
    guarantee.

    Args:
        batch_id: The batch to reverse.
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        ImportBatchNotFoundError: If the batch does not exist.
    """
    with connect(db_path) as conn:
        if _get_batch_conn(conn, batch_id) is None:
            raise ImportBatchNotFoundError(f"No import batch with id {batch_id}")
        conn.execute("BEGIN")
        try:
            execute(conn, "DELETE FROM pay_run WHERE import_batch_id = ?", (batch_id,))
            execute(conn, "DELETE FROM import_batch WHERE id = ?", (batch_id,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("import_batch_reversed", batch_id=batch_id)


# ── Internal ──────────────────────────────────────────────────────────────────


def _has_finalized_run(conn: sqlite3.Connection, batch_id: int) -> bool:
    """Return whether the batch has any finalized run."""
    row = fetch_one(
        conn,
        "SELECT 1 FROM pay_run WHERE import_batch_id = ? AND status = 'finalized' LIMIT 1",
        (batch_id,),
    )
    return row is not None


def _guard_reconciles(line: PayLine) -> None:
    """Raise if a stored imported line's net does not reconcile.

    Shares the single net formula with the native path
    (:func:`payette.services.payruns.reconciled_net`) so the two guards can never
    diverge.
    """
    expected = reconciled_net(line)
    if expected != line.net:
        raise LineReconciliationError(
            f"Imported line {line.id} net {line.net} does not equal {expected}"
        )


def _prefixed(alias: str, columns: str) -> str:
    """Prefix a comma-separated column list with a table alias for a JOIN read."""
    return ", ".join(f"{alias}.{name.strip()}" for name in columns.split(","))
