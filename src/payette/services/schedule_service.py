# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Pay-schedule persistence + suggestion service.

CRUD for the per-frequency :class:`~payette.models.pay_schedule.PaySchedule`
rules (one ``pay_schedule`` row per frequency), plus :func:`suggest_for_run`,
which the *New Pay Run* dialog calls to pre-fill a frequency's next pay date and
period.

The pure date arithmetic lives in :mod:`payette.schedule`; this service only
supplies it a **reference date**, using the
"most recent scheduled date not yet run" basis, achieved here purely by choosing
that reference: the day after the latest recorded run for the frequency (so a late
run still fills the intended past date), or today when there is no history. The
date engine stays a pure function of ``(rule, reference_date)``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from payette.db import connect, execute, fetch_all, fetch_one
from payette.logging import get_logger
from payette.models.pay_schedule import PaySchedule
from payette.schedule import PayDates, suggest_pay_dates

_logger = get_logger("payette.services.schedule")

# The full ``pay_schedule`` column list, shared by the read helpers.
_COLUMNS = (
    "id, pay_period, rule_kind, weekday, ordinal, day_of_month, "
    "second_day_of_month, anchor_date, period_rule, active, created_at"
)


def get_schedule(pay_period: int, *, db_path: Path | str | None = None) -> PaySchedule | None:
    """Return the schedule rule for ``pay_period``, or ``None`` if none is set."""
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            f"SELECT {_COLUMNS} FROM pay_schedule WHERE pay_period = ?",
            (pay_period,),
        )
    return PaySchedule.from_row(row) if row is not None else None


def list_schedules(*, db_path: Path | str | None = None) -> list[PaySchedule]:
    """Return every configured schedule rule (ordered by frequency)."""
    with connect(db_path) as conn:
        rows = fetch_all(conn, f"SELECT {_COLUMNS} FROM pay_schedule ORDER BY pay_period")
    return [PaySchedule.from_row(row) for row in rows]


def save_schedule(schedule: PaySchedule, *, db_path: Path | str | None = None) -> PaySchedule:
    """Upsert the rule for its frequency and return the stored rule.

    Keyed on ``pay_period`` (UNIQUE): saving replaces any existing rule for that
    frequency. ``created_at`` is stamped on first insert and preserved on update.

    Args:
        schedule: The validated rule to persist.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The rule as re-read from the database.
    """
    created_at = (
        schedule.created_at.isoformat() if schedule.created_at else datetime.now(UTC).isoformat()
    )
    anchor = schedule.anchor_date.isoformat() if schedule.anchor_date else None
    with connect(db_path) as conn:
        execute(
            conn,
            "INSERT INTO pay_schedule ("
            "  pay_period, rule_kind, weekday, ordinal, day_of_month, "
            "  second_day_of_month, anchor_date, period_rule, active, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(pay_period) DO UPDATE SET "
            "  rule_kind = excluded.rule_kind, "
            "  weekday = excluded.weekday, "
            "  ordinal = excluded.ordinal, "
            "  day_of_month = excluded.day_of_month, "
            "  second_day_of_month = excluded.second_day_of_month, "
            "  anchor_date = excluded.anchor_date, "
            "  period_rule = excluded.period_rule, "
            "  active = excluded.active",
            (
                schedule.pay_period,
                schedule.rule_kind,
                schedule.weekday,
                schedule.ordinal,
                schedule.day_of_month,
                schedule.second_day_of_month,
                anchor,
                schedule.period_rule,
                1 if schedule.active else 0,
                created_at,
            ),
        )
    _logger.info("pay_schedule_saved", pay_period=schedule.pay_period, rule_kind=schedule.rule_kind)
    stored = get_schedule(schedule.pay_period, db_path=db_path)
    assert stored is not None  # just written
    return stored


def delete_schedule(pay_period: int, *, db_path: Path | str | None = None) -> None:
    """Remove the schedule rule for ``pay_period`` (a no-op if none exists)."""
    with connect(db_path) as conn:
        execute(conn, "DELETE FROM pay_schedule WHERE pay_period = ?", (pay_period,))
    _logger.info("pay_schedule_deleted", pay_period=pay_period)


def _last_run_pay_date(pay_period: int, *, db_path: Path | str | None) -> date | None:
    """Return the latest recorded pay date for ``pay_period``, or ``None``."""
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            "SELECT MAX(pay_date) AS last_pay_date FROM pay_run WHERE pay_period = ?",
            (pay_period,),
        )
    if row is None or row["last_pay_date"] is None:
        return None
    return date.fromisoformat(str(row["last_pay_date"]))


def suggest_for_run(
    pay_period: int,
    *,
    today: date | None = None,
    db_path: Path | str | None = None,
) -> PayDates | None:
    """Suggest the next pay date + period for ``pay_period`` from its schedule.

    Returns ``None`` when no active rule is configured for the frequency, so the
    dialog can fall back to its blank/today behaviour. Otherwise computes the
    reference date on the "most recent not-yet-run" basis (the day after the
    latest recorded run for the frequency, or ``today`` when there is none) and
    runs the pure :func:`payette.schedule.suggest_pay_dates`.

    Args:
        pay_period: The run's frequency (52/26/24/12).
        today: The reference "now" (defaults to :meth:`date.today`); injectable
            for deterministic tests.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The suggested :class:`~payette.schedule.PayDates`, or ``None`` when no
        active rule exists for the frequency.
    """
    rule = get_schedule(pay_period, db_path=db_path)
    if rule is None or not rule.active:
        return None

    # "Most recent not-yet-run" basis: search from the day after the latest
    # recorded run for this frequency, so the next scheduled date after it is
    # suggested even when that date is already in the past (a late run fills the
    # intended date). With no history, search from today.
    last = _last_run_pay_date(pay_period, db_path=db_path)
    if last is not None:
        reference = last + timedelta(days=1)
    else:
        reference = today if today is not None else date.today()
    return suggest_pay_dates(rule, reference)
