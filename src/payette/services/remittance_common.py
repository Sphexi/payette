# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared scaffolding for the CRA and Revenu Québec remittance services (D2).

:mod:`payette.services.remittances` (CRA) and
:mod:`payette.services.rq_remittances` (Revenu Québec) are near-mirror modules:
they compute per-period source-deduction totals over finalized native pay lines,
persist them, and track a pending/remitted status. This module holds the pieces
that are genuinely identical between the two — the pure calendar helpers, the
TEXT-money parser, the write-transaction wrapper, and the period-row upsert — so
the mechanical date/business-day and persistence math is single-source.

**Jurisdiction-specific logic stays in the two modules.** The remitter-frequency
tiers, the per-line aggregation (which components count toward the CRA vs. RQ —
notably the Quebec exclusion the CRA path applies but the RQ path must not), and
the FSS employer-contribution calc are deliberately *not* here: only the truly
shared scaffolding is folded out — no invented logic, no over-abstraction.
"""

from __future__ import annotations

import calendar
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

from payette.db import execute
from payette.formatting import decimal_from_text


def last_day_of_month(year: int, month: int) -> date:
    """Return the last calendar day of ``month`` in ``year``.

    Args:
        year: The calendar year.
        month: The month (1-12).

    Returns:
        The inclusive last day of the month.
    """
    return date(year, month, calendar.monthrange(year, month)[1])


def fifteenth_of_next_month(year: int, month: int) -> date:
    """Return the 15th of the month after ``(year, month)``.

    Wraps to January 15 of the following year past a December period — the monthly
    and quarterly due-date rules both roll into the next year.

    Args:
        year: The calendar year.
        month: The month (1-12).

    Returns:
        The 15th of the following month.
    """
    if month == 12:
        return date(year + 1, 1, 15)
    return date(year, month + 1, 15)


def tenth_of_next_month(year: int, month: int) -> date:
    """Return the 10th of the month after ``(year, month)``.

    Wraps to January 10 of the following year past a December period. Used by the
    twice-monthly / Threshold-1 second-half due-date rule.

    Args:
        year: The calendar year.
        month: The month (1-12).

    Returns:
        The 10th of the following month.
    """
    if month == 12:
        return date(year + 1, 1, 10)
    return date(year, month + 1, 10)


def parse_decimal(value: object) -> Decimal:
    """Parse a stored TEXT money value into a :class:`~decimal.Decimal`.

    Args:
        value: The raw column value read from SQLite (a canonical decimal string).

    Returns:
        The value as a :class:`~decimal.Decimal` (never a float).
    """
    return decimal_from_text(value)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run a write block in an explicit ``BEGIN``/``COMMIT`` transaction.

    Commits on clean exit; rolls back and re-raises on any exception. Both
    remittance services use this to make their persist/status writes atomic.

    Args:
        conn: An open SQLite connection.

    Yields:
        Control to the caller's write block.
    """
    conn.execute("BEGIN")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def upsert_period_row(
    conn: sqlite3.Connection,
    *,
    table: str,
    money_fields: Sequence[str],
    tax_year: int,
    period_label: str,
    due_date: date,
    money_values: Sequence[str],
) -> None:
    """Insert-or-update one remittance period row, preserving its status mark.

    A new period inserts with the table's default (``pending``) status; an existing
    period updates only its money and due-date columns via ``ON CONFLICT(tax_year,
    period_label)`` so a prior ``remitted`` mark survives a recomputation. Requires
    the table's unique index on ``(tax_year, period_label)``.

    Only ``table`` and ``money_fields`` are interpolated into the SQL — both are
    module-level constants supplied by the caller, never operator input — while
    every value is bound as a parameter (Rule: parameterized SQL only).

    Args:
        conn: An open SQLite connection (inside a transaction).
        table: The remittance table name (``"remittance"`` or ``"rq_remittance"``).
        money_fields: The ordered money column names to write, matching
            ``money_values`` positionally.
        tax_year: The period's tax year.
        period_label: The period's unique-within-year label.
        due_date: The period's remittance due date.
        money_values: The canonical decimal strings for ``money_fields``, in order.
    """
    updates = ", ".join(f"{field} = excluded.{field}" for field in money_fields)
    columns = "tax_year, period_label, due_date, " + ", ".join(money_fields)
    placeholders = ", ".join("?" for _ in range(3 + len(money_fields)))
    execute(
        conn,
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders}) "
        "ON CONFLICT(tax_year, period_label) DO UPDATE SET "
        f"due_date = excluded.due_date, {updates}",
        [tax_year, period_label, due_date.isoformat(), *money_values],
    )


def delete_stale_pending_periods(
    conn: sqlite3.Connection,
    *,
    table: str,
    tax_year: int,
    kept_labels: Sequence[str],
) -> int:
    """Delete this year's remittance rows that are no longer computed, if pending.

    A period whose activity later nets away (e.g. a reversing adjustment removes
    its only contributing lines, or a remitter-frequency change re-buckets the
    year) drops out of the recomputed set, but its previously-persisted row would
    otherwise linger with stale figures. This reconciles the table to the computed
    truth by removing each row for ``tax_year`` whose ``period_label`` is **not**
    in ``kept_labels`` — but **only when it is still ``pending``**. A period the
    operator already marked ``remitted`` is preserved: that mark is their record
    that money was sent (possibly on the pre-reversal figures), so it must survive
    rather than vanish silently.

    Only ``table`` is interpolated into the SQL — a module-level constant supplied
    by the caller, never operator input — while every value is bound as a parameter
    (Rule: parameterized SQL only). Call inside the same write transaction as the
    upsert loop.

    Args:
        conn: An open SQLite connection (inside a transaction).
        table: The remittance table name (``"remittance"`` or ``"rq_remittance"``).
        tax_year: The tax year to reconcile.
        kept_labels: The period labels that are still computed (kept). When empty
            (all activity removed), every ``pending`` row for the year is deleted.

    Returns:
        The number of stale ``pending`` rows deleted.
    """
    if kept_labels:
        placeholders = ", ".join("?" for _ in kept_labels)
        cur = execute(
            conn,
            f"DELETE FROM {table} WHERE tax_year = ? AND status = 'pending' "
            f"AND period_label NOT IN ({placeholders})",
            [tax_year, *kept_labels],
        )
    else:
        cur = execute(
            conn,
            f"DELETE FROM {table} WHERE tax_year = ? AND status = 'pending'",
            [tax_year],
        )
    return cur.rowcount
