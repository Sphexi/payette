"""Unit tests for the persisted cheque-number assignment service (S31, G2 #1)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

from payette.db import connect, execute
from payette.services.cheque_assignment_service import (
    get_cheque_assignment,
    record_cheque_assignment,
)


def _insert_run(db_path: Path) -> int:
    """Insert a minimal pay_run and return its id (FK target for the assignment)."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, 12, 'native', 'finalized', ?)",
                (
                    date(2026, 1, 15).isoformat(),
                    date(2026, 1, 1).isoformat(),
                    date(2026, 1, 14).isoformat(),
                    datetime.now(UTC).isoformat(),
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def test_get_is_none_before_record(initialized_db: Path) -> None:
    run_id = _insert_run(initialized_db)
    assert get_cheque_assignment(run_id, db_path=initialized_db) is None


def test_record_then_get_round_trips(initialized_db: Path) -> None:
    run_id = _insert_run(initialized_db)
    record_cheque_assignment(run_id, 500, 3, db_path=initialized_db)
    stored = get_cheque_assignment(run_id, db_path=initialized_db)
    assert stored is not None
    assert stored.first_cheque_number == 500
    assert stored.cheque_count == 3


def test_record_upserts_keeping_run_key(initialized_db: Path) -> None:
    run_id = _insert_run(initialized_db)
    record_cheque_assignment(run_id, 500, 3, db_path=initialized_db)
    # A re-record (e.g. an employee's payment method changed) refreshes the count.
    record_cheque_assignment(run_id, 500, 2, db_path=initialized_db)
    stored = get_cheque_assignment(run_id, db_path=initialized_db)
    assert stored is not None
    assert stored.first_cheque_number == 500
    assert stored.cheque_count == 2
