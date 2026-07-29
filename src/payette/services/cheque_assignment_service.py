# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Persisted cheque-number assignments per pay run.

The cheque register draws sequential numbers from
``app_settings.next_cheque_number`` and advances that running counter the first
time a run's register is generated. If the operator regenerates the same run's
register (a re-print, a layout change), the numbers must be **reused** rather than
drawn fresh — otherwise the re-render burns numbers and no longer matches the
cheques already written, and the counter races ahead.

This records the ``(first_cheque_number, cheque_count)`` assigned to each run so a
regeneration reproduces it exactly. One row per run (``pay_run_id`` primary key);
the row is dropped with its run (``ON DELETE CASCADE``). No money is stored here —
only the integer cheque numbers and the assignment timestamp.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from payette.db import connect, execute, fetch_one


@dataclass(frozen=True)
class ChequeAssignment:
    """The cheque numbers assigned to one run's register.

    Attributes:
        pay_run_id: The run whose register these numbers belong to.
        first_cheque_number: The number assigned to the first cheque entry.
        cheque_count: How many cheques were written (the last number is
            ``first_cheque_number + cheque_count - 1``).
    """

    pay_run_id: int
    first_cheque_number: int
    cheque_count: int


def get_cheque_assignment(
    pay_run_id: int, *, db_path: Path | str | None = None
) -> ChequeAssignment | None:
    """Return the recorded cheque assignment for ``pay_run_id``, or ``None``.

    Args:
        pay_run_id: The run to look up.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The stored :class:`ChequeAssignment`, or ``None`` if the run's register
        has not been generated yet.
    """
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            "SELECT pay_run_id, first_cheque_number, cheque_count "
            "FROM cheque_assignment WHERE pay_run_id = ?",
            (pay_run_id,),
        )
    if row is None:
        return None
    return ChequeAssignment(
        pay_run_id=int(row["pay_run_id"]),
        first_cheque_number=int(row["first_cheque_number"]),
        cheque_count=int(row["cheque_count"]),
    )


def record_cheque_assignment(
    pay_run_id: int,
    first_cheque_number: int,
    cheque_count: int,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Insert-or-update the cheque assignment for ``pay_run_id``.

    Upserts so a regeneration that produces a different count (e.g. an employee's
    payment method changed) keeps the same first number but refreshes the count.

    Args:
        pay_run_id: The run whose register was generated.
        first_cheque_number: The number assigned to the first cheque entry.
        cheque_count: How many cheques were written.
        db_path: Optional database target. Defaults to the configured database.
    """
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            execute(
                conn,
                "INSERT INTO cheque_assignment "
                "(pay_run_id, first_cheque_number, cheque_count, assigned_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(pay_run_id) DO UPDATE SET "
                "first_cheque_number = excluded.first_cheque_number, "
                "cheque_count = excluded.cheque_count, "
                "assigned_at = excluded.assigned_at",
                (pay_run_id, first_cheque_number, cheque_count, datetime.now(UTC).isoformat()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
