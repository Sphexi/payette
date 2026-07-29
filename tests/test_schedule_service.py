"""Tests for the pay-schedule persistence + suggestion service.

Exercises the ``pay_schedule`` migration, CRUD round-trips, and the
``suggest_for_run`` "most recent not-yet-run" reference-date basis (a
deliberate design decision) — including a late run that fills an intended past date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

from payette.db import connect, execute, fetch_one
from payette.models.pay_schedule import (
    PERIOD_ENDS_ON_PAY_DATE,
    RULE_ANCHOR_CYCLE,
    RULE_NTH_WEEKDAY,
    PaySchedule,
)
from payette.services.schedule_service import (
    delete_schedule,
    get_schedule,
    list_schedules,
    save_schedule,
    suggest_for_run,
)

MONDAY = 0


def _insert_run(db_path: Path, pay_date: date, pay_period: int) -> None:
    """Insert a minimal finalized native pay run for history-based tests."""
    with connect(db_path) as conn:
        execute(
            conn,
            "INSERT INTO pay_run (pay_date, period_start, period_end, pay_period, "
            "origin, status, created_at) VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
            (
                pay_date.isoformat(),
                pay_date.isoformat(),
                pay_date.isoformat(),
                pay_period,
                datetime.now(UTC).isoformat(),
            ),
        )


class TestMigration:
    def test_pay_schedule_table_exists(self, initialized_db: Path) -> None:
        with connect(initialized_db) as conn:
            row = fetch_one(
                conn,
                "SELECT name FROM sqlite_master WHERE type='table' AND name='pay_schedule'",
            )
        assert row is not None

    def test_pay_period_is_unique(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        # A second save for the same frequency upserts rather than duplicating.
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=1),
            db_path=initialized_db,
        )
        assert len(list_schedules(db_path=initialized_db)) == 1


class TestCrud:
    def test_save_and_get_round_trip(self, initialized_db: Path) -> None:
        saved = save_schedule(
            PaySchedule(
                pay_period=26,
                rule_kind=RULE_ANCHOR_CYCLE,
                anchor_date=date(2026, 1, 9),
                period_rule=PERIOD_ENDS_ON_PAY_DATE,
            ),
            db_path=initialized_db,
        )
        assert saved.created_at is not None
        loaded = get_schedule(26, db_path=initialized_db)
        assert loaded is not None
        assert loaded.rule_kind == RULE_ANCHOR_CYCLE
        assert loaded.anchor_date == date(2026, 1, 9)
        assert loaded.period_rule == PERIOD_ENDS_ON_PAY_DATE
        assert loaded.active is True

    def test_upsert_preserves_created_at(self, initialized_db: Path) -> None:
        first = save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        second = save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=1),
            db_path=initialized_db,
        )
        assert second.created_at == first.created_at
        assert second.ordinal == 1

    def test_get_missing_is_none(self, initialized_db: Path) -> None:
        assert get_schedule(52, db_path=initialized_db) is None

    def test_delete(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        delete_schedule(12, db_path=initialized_db)
        assert get_schedule(12, db_path=initialized_db) is None

    def test_delete_missing_is_noop(self, initialized_db: Path) -> None:
        delete_schedule(24, db_path=initialized_db)  # does not raise

    def test_inactive_rule_round_trips(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(
                pay_period=12,
                rule_kind=RULE_NTH_WEEKDAY,
                weekday=MONDAY,
                ordinal=3,
                active=False,
            ),
            db_path=initialized_db,
        )
        loaded = get_schedule(12, db_path=initialized_db)
        assert loaded is not None
        assert loaded.active is False


class TestSuggestForRun:
    def test_no_rule_returns_none(self, initialized_db: Path) -> None:
        assert suggest_for_run(12, today=date(2026, 1, 22), db_path=initialized_db) is None

    def test_inactive_rule_returns_none(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(
                pay_period=12,
                rule_kind=RULE_NTH_WEEKDAY,
                weekday=MONDAY,
                ordinal=3,
                active=False,
            ),
            db_path=initialized_db,
        )
        assert suggest_for_run(12, today=date(2026, 1, 22), db_path=initialized_db) is None

    def test_no_history_uses_today(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        result = suggest_for_run(12, today=date(2026, 1, 22), db_path=initialized_db)
        assert result is not None
        # 3rd Monday Jan (19) is past → next is February's.
        assert result.pay_date == date(2026, 2, 16)

    def test_history_advances_past_last_run(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        # Last run was February's pay date; the next scheduled after it is March.
        _insert_run(initialized_db, date(2026, 2, 16), 12)
        result = suggest_for_run(12, today=date(2026, 3, 1), db_path=initialized_db)
        assert result is not None
        assert result.pay_date == date(2026, 3, 16)

    def test_late_run_fills_intended_past_date(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        # Last run was November; we are now well past — the most recent not-yet-run
        # scheduled date is December's (in the past relative to "today"), not the
        # next future one. This is the "most recent not-yet-run" basis.
        _insert_run(initialized_db, date(2026, 11, 16), 12)
        result = suggest_for_run(12, today=date(2027, 1, 5), db_path=initialized_db)
        assert result is not None
        assert result.pay_date == date(2026, 12, 21)

    def test_history_is_scoped_to_frequency(self, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        # A run for a *different* frequency must not affect the monthly suggestion.
        _insert_run(initialized_db, date(2026, 6, 30), 26)
        result = suggest_for_run(12, today=date(2026, 1, 22), db_path=initialized_db)
        assert result is not None
        assert result.pay_date == date(2026, 2, 16)
