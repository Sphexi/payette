"""Unit tests for the persisted EFT file-creation-number service (S31, G2 #1 follow-on)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

from payette.db import connect, execute
from payette.services.eft_assignment_service import (
    get_eft_assignment,
    record_eft_assignment,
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
    assert get_eft_assignment(run_id, db_path=initialized_db) is None


def test_record_then_get_round_trips(initialized_db: Path) -> None:
    run_id = _insert_run(initialized_db)
    record_eft_assignment(run_id, 42, "cpa005", db_path=initialized_db)
    stored = get_eft_assignment(run_id, db_path=initialized_db)
    assert stored is not None
    assert stored.file_creation_number == 42
    assert stored.format_key == "cpa005"


def test_record_upserts_keeping_number_refreshing_format(initialized_db: Path) -> None:
    run_id = _insert_run(initialized_db)
    record_eft_assignment(run_id, 42, "cpa005", db_path=initialized_db)
    # A regeneration with a different bank format keeps the number, refreshes the format.
    record_eft_assignment(run_id, 42, "cpa005-td", db_path=initialized_db)
    stored = get_eft_assignment(run_id, db_path=initialized_db)
    assert stored is not None
    assert stored.file_creation_number == 42
    assert stored.format_key == "cpa005-td"
