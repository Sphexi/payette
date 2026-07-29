# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Pure pay-date suggestion engine.

Turns a :class:`~payette.models.pay_schedule.PaySchedule` rule into concrete
dates: the next scheduled pay date on/after a reference date, plus the period
start/end derived from the rule's period-derivation setting. **Deterministic,
dates only** — no I/O, no ``Decimal``, no money, no timestamps (calendar dates,
so it is DST-agnostic). This is a pure, testable function; the service layer
(:mod:`payette.services.schedule_service`) decides the
*reference date* (from run history, using the "most recent not-yet-run" basis)
and this module does the arithmetic.

The one external dependency is the shared statutory-holiday calendar
(:mod:`payette.holidays`), used **only** to resolve a "last business day of the
month" anchor — a deliberate target, not the deferred weekend/holiday *shift* of a
computed pay date (that shift is still deferred).

Period derivation is expressed uniformly in terms of the schedule's own adjacent
scheduled dates, so it is correct across month boundaries, 28-31-day months, and
leap years for every rule kind:

* the **nominal period** ends on the pay date and starts the day after the
  *previous* scheduled date: ``(prev + 1 day) … pay_date``. For weekly/biweekly
  this is exactly a 7/14-day period; for monthly/semi-monthly it is the span
  between consecutive scheduled dates.
* ``period_ends_on_pay_date`` returns the nominal period.
* ``prior_period`` (the arrears default) returns the nominal period shifted back
  one cycle: ``(prev2 + 1 day) … prev``.
* ``calendar_month`` returns the calendar month containing the pay date.
"""

from __future__ import annotations

import calendar
import math
from datetime import date, timedelta
from typing import NamedTuple

from payette.holidays import is_business_day, next_business_day
from payette.models.pay_schedule import (
    DOM_LAST_BUSINESS_DAY,
    DOM_LAST_DAY,
    ORDINAL_LAST,
    PERIOD_CALENDAR_MONTH,
    PERIOD_ENDS_ON_PAY_DATE,
    PERIOD_PRIOR,
    RULE_ANCHOR_CYCLE,
    RULE_DAY_OF_MONTH,
    RULE_NTH_WEEKDAY,
    RULE_TWO_DAYS,
    RULE_WEEKDAY_ANCHOR,
    PaySchedule,
)

# Cycle lengths (days) for the two anchor-driven frequencies.
_BIWEEKLY_DAYS = 14
_WEEKLY_DAYS = 7
# Safety bound when scanning month-by-month for a monthly/semi-monthly date; the
# rules always produce a date within one or two months, so this is never reached.
_MAX_MONTH_SCAN = 400
_ONE_DAY = timedelta(days=1)


class PayDates(NamedTuple):
    """The suggested pay date and period bounds for one run.

    Attributes:
        pay_date: The next scheduled pay date on/after the reference date.
        period_start: First day of the derived pay period.
        period_end: Last day of the derived pay period.
    """

    pay_date: date
    period_start: date
    period_end: date


# --------------------------------------------------------------------------- #
# Month / weekday primitives
# --------------------------------------------------------------------------- #
def _last_day_of_month(year: int, month: int) -> date:
    """Return the last calendar day of ``month``/``year``."""
    return date(year, month, calendar.monthrange(year, month)[1])


def _last_business_day(year: int, month: int) -> date:
    """Return the last CRA business day of ``month``/``year``.

    Walks back from the last calendar day past weekends and CRA-recognized public
    holidays (shared :mod:`payette.holidays` calendar). This resolves the *anchor*
    "last business day"; it is not the deferred pay-date shift.
    """
    day = _last_day_of_month(year, month)
    while not is_business_day(day):
        day -= _ONE_DAY
    return day


def _nth_weekday(year: int, month: int, weekday: int, ordinal: int) -> date:
    """Return the ``ordinal``-th ``weekday`` of ``month`` (ordinal ``-1`` = last)."""
    if ordinal == ORDINAL_LAST:
        last = _last_day_of_month(year, month)
        offset = (last.weekday() - weekday) % 7
        return last - timedelta(days=offset)
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (ordinal - 1) * 7)


def _resolve_day(year: int, month: int, day_value: int) -> date:
    """Resolve a day-of-month anchor (a fixed day or a *last* sentinel) to a date.

    A fixed day beyond the month's length clamps to the last day (so "the 31st" is
    the 28th-31st depending on the month).
    """
    if day_value == DOM_LAST_DAY:
        return _last_day_of_month(year, month)
    if day_value == DOM_LAST_BUSINESS_DAY:
        return _last_business_day(year, month)
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day_value, last))


def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


# --------------------------------------------------------------------------- #
# Per-rule scheduled-date enumeration
# --------------------------------------------------------------------------- #
def _month_candidates(rule: PaySchedule, year: int, month: int) -> list[date]:
    """Return the scheduled date(s) that fall in ``month`` for a month-based rule.

    One date for ``nth_weekday`` / ``day_of_month``; up to two (sorted, de-duped)
    for the semi-monthly ``two_days`` rule.
    """
    if rule.rule_kind == RULE_NTH_WEEKDAY:
        assert rule.weekday is not None and rule.ordinal is not None
        return [_nth_weekday(year, month, rule.weekday, rule.ordinal)]
    if rule.rule_kind == RULE_DAY_OF_MONTH:
        assert rule.day_of_month is not None
        return [_resolve_day(year, month, rule.day_of_month)]
    if rule.rule_kind == RULE_TWO_DAYS:
        assert rule.day_of_month is not None and rule.second_day_of_month is not None
        days = {
            _resolve_day(year, month, rule.day_of_month),
            _resolve_day(year, month, rule.second_day_of_month),
        }
        return sorted(days)
    raise ValueError(f"{rule.rule_kind} is not a month-based rule")  # pragma: no cover


def _is_cycle_rule(rule: PaySchedule) -> bool:
    """Whether ``rule`` is an anchor/weekday cycle (vs a month-based rule)."""
    return rule.rule_kind in (RULE_ANCHOR_CYCLE, RULE_WEEKDAY_ANCHOR)


def _cycle_length(rule: PaySchedule) -> int:
    """Return the day length of a cycle rule's period (14 biweekly, 7 weekly)."""
    return _BIWEEKLY_DAYS if rule.rule_kind == RULE_ANCHOR_CYCLE else _WEEKLY_DAYS


def next_scheduled_on_or_after(rule: PaySchedule, reference: date) -> date:
    """Return the earliest scheduled pay date that is on/after ``reference``."""
    if rule.rule_kind == RULE_ANCHOR_CYCLE:
        assert rule.anchor_date is not None
        diff = (reference - rule.anchor_date).days
        candidate = rule.anchor_date + timedelta(
            days=_BIWEEKLY_DAYS * math.ceil(diff / _BIWEEKLY_DAYS)
        )
        while candidate < reference:  # pragma: no cover - ceil guarantees >= reference
            candidate += timedelta(days=_BIWEEKLY_DAYS)
        return candidate
    if rule.rule_kind == RULE_WEEKDAY_ANCHOR:
        assert rule.weekday is not None
        return reference + timedelta(days=(rule.weekday - reference.weekday()) % 7)

    year, month = reference.year, reference.month
    for _ in range(_MAX_MONTH_SCAN):
        upcoming = [d for d in _month_candidates(rule, year, month) if d >= reference]
        if upcoming:
            return min(upcoming)
        year, month = _next_month(year, month)
    raise ValueError("no scheduled date found; rule may be malformed")  # pragma: no cover


def previous_scheduled_before(rule: PaySchedule, moment: date) -> date:
    """Return the latest scheduled pay date strictly before ``moment``."""
    if _is_cycle_rule(rule):
        length = _cycle_length(rule)
        candidate = next_scheduled_on_or_after(rule, moment)
        while candidate >= moment:
            candidate -= timedelta(days=length)
        return candidate

    year, month = moment.year, moment.month
    for _ in range(_MAX_MONTH_SCAN):
        earlier = [d for d in _month_candidates(rule, year, month) if d < moment]
        if earlier:
            return max(earlier)
        year, month = _prev_month(year, month)
    raise ValueError("no prior scheduled date found; rule may be malformed")  # pragma: no cover


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def suggest_pay_dates(rule: PaySchedule, reference_date: date) -> PayDates:
    """Suggest the pay date and period bounds for a run, from ``reference_date``.

    Returns the next scheduled pay date on/after ``reference_date`` and the period
    start/end from the rule's ``period_rule`` (default arrears / ``prior_period``).
    Pure and deterministic; correct across month boundaries and leap years.

    Args:
        rule: The frequency's validated pay-schedule rule.
        reference_date: The date to search from (the service passes the day after
            the last recorded run for this frequency, or today when there is none).

    Returns:
        The suggested :class:`PayDates`.
    """
    scheduled = next_scheduled_on_or_after(rule, reference_date)
    previous = previous_scheduled_before(rule, scheduled)

    if rule.period_rule == PERIOD_CALENDAR_MONTH:
        start = date(scheduled.year, scheduled.month, 1)
        end = _last_day_of_month(scheduled.year, scheduled.month)
    elif rule.period_rule == PERIOD_PRIOR:
        # Arrears: the completed period ending at the previous scheduled date.
        before_previous = previous_scheduled_before(rule, previous)
        start = before_previous + _ONE_DAY
        end = previous
    else:  # PERIOD_ENDS_ON_PAY_DATE — the nominal period ending on the scheduled date.
        assert rule.period_rule == PERIOD_ENDS_ON_PAY_DATE
        start = previous + _ONE_DAY
        end = scheduled

    # The work period stays anchored to the scheduled date; the disbursement (pay)
    # date rolls forward off a weekend / CRA-recognized public holiday to the next
    # business day, now that the shared holiday calendar exists. Always overridable
    # in the New Pay Run dialog.
    pay_date = next_business_day(scheduled)

    return PayDates(pay_date=pay_date, period_start=start, period_end=end)
