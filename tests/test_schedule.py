"""Exhaustive tests for the pure pay-date suggestion engine.

Covers every rule kind and period-derivation rule across month boundaries,
short months, leap years, the *last weekday* / *last business day* cases, and the
biweekly year-boundary rollover — plus :class:`PaySchedule` model validation. All
dates only; no money — this module introduces no tax items.
"""

from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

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
from payette.schedule import (
    next_scheduled_on_or_after,
    previous_scheduled_before,
    suggest_pay_dates,
)

MONDAY = 0
FRIDAY = 4

# Third Monday of every month in 2026 (CRA-independent calendar facts).
THIRD_MONDAYS_2026 = [
    (1, date(2026, 1, 19)),
    (2, date(2026, 2, 16)),
    (3, date(2026, 3, 16)),
    (4, date(2026, 4, 20)),
    (5, date(2026, 5, 18)),
    (6, date(2026, 6, 15)),
    (7, date(2026, 7, 20)),
    (8, date(2026, 8, 17)),
    (9, date(2026, 9, 21)),
    (10, date(2026, 10, 19)),
    (11, date(2026, 11, 16)),
    (12, date(2026, 12, 21)),
]


def _monthly_nth(weekday: int, ordinal: int, period_rule: str = PERIOD_PRIOR) -> PaySchedule:
    return PaySchedule(
        pay_period=12,
        rule_kind=RULE_NTH_WEEKDAY,
        weekday=weekday,
        ordinal=ordinal,
        period_rule=period_rule,
    )


class TestNthWeekday:
    """Monthly nth-weekday rule."""

    @pytest.mark.parametrize(("month", "expected"), THIRD_MONDAYS_2026)
    def test_third_monday_each_month(self, month: int, expected: date) -> None:
        rule = _monthly_nth(MONDAY, 3)
        assert next_scheduled_on_or_after(rule, date(2026, month, 1)) == expected

    @pytest.mark.parametrize(
        ("year", "month", "expected"),
        [
            (2026, 1, date(2026, 1, 30)),  # last Friday January 2026
            (2026, 2, date(2026, 2, 27)),  # last Friday February (28-day month)
            (2024, 2, date(2024, 2, 23)),  # leap February
            (2026, 5, date(2026, 5, 29)),
        ],
    )
    def test_last_friday(self, year: int, month: int, expected: date) -> None:
        rule = _monthly_nth(FRIDAY, ORDINAL_LAST)
        assert next_scheduled_on_or_after(rule, date(year, month, 1)) == expected

    def test_next_rolls_to_following_month_when_past(self) -> None:
        rule = _monthly_nth(MONDAY, 3)
        # 2026-01-20 is after the 3rd Monday (Jan 19) → next is February's.
        assert next_scheduled_on_or_after(rule, date(2026, 1, 20)) == date(2026, 2, 16)

    def test_reference_on_the_day_returns_that_day(self) -> None:
        rule = _monthly_nth(MONDAY, 3)
        assert next_scheduled_on_or_after(rule, date(2026, 1, 19)) == date(2026, 1, 19)


class TestDayOfMonth:
    """Monthly day-of-month rule, including clamping and the *last* sentinels."""

    def test_fixed_day(self) -> None:
        rule = PaySchedule(pay_period=12, rule_kind=RULE_DAY_OF_MONTH, day_of_month=15)
        assert next_scheduled_on_or_after(rule, date(2026, 3, 1)) == date(2026, 3, 15)

    @pytest.mark.parametrize(
        ("year", "month", "expected"),
        [
            (2026, 1, date(2026, 1, 31)),
            (2026, 2, date(2026, 2, 28)),  # clamps to 28 in a short month
            (2024, 2, date(2024, 2, 29)),  # leap-year clamp to 29
            (2026, 4, date(2026, 4, 30)),  # clamps to 30
        ],
    )
    def test_day_31_clamps_to_month_length(self, year: int, month: int, expected: date) -> None:
        rule = PaySchedule(pay_period=12, rule_kind=RULE_DAY_OF_MONTH, day_of_month=31)
        assert next_scheduled_on_or_after(rule, date(year, month, 1)) == expected

    def test_last_day_sentinel(self) -> None:
        rule = PaySchedule(pay_period=12, rule_kind=RULE_DAY_OF_MONTH, day_of_month=DOM_LAST_DAY)
        assert next_scheduled_on_or_after(rule, date(2026, 2, 1)) == date(2026, 2, 28)

    def test_last_business_day_walks_back_over_weekend(self) -> None:
        # May 31 2026 is a Sunday, May 30 a Saturday → last business day is May 29.
        rule = PaySchedule(
            pay_period=12, rule_kind=RULE_DAY_OF_MONTH, day_of_month=DOM_LAST_BUSINESS_DAY
        )
        assert next_scheduled_on_or_after(rule, date(2026, 5, 1)) == date(2026, 5, 29)


class TestTwoDaysSemiMonthly:
    """Semi-monthly two-anchor rule (fixed calendar days)."""

    def test_15th_and_last(self) -> None:
        rule = PaySchedule(
            pay_period=24,
            rule_kind=RULE_TWO_DAYS,
            day_of_month=15,
            second_day_of_month=DOM_LAST_DAY,
        )
        assert next_scheduled_on_or_after(rule, date(2026, 2, 1)) == date(2026, 2, 15)
        assert next_scheduled_on_or_after(rule, date(2026, 2, 16)) == date(2026, 2, 28)
        # After the last of February, the next is March 15.
        assert next_scheduled_on_or_after(rule, date(2026, 3, 1)) == date(2026, 3, 15)

    def test_previous_crosses_month_boundary(self) -> None:
        rule = PaySchedule(
            pay_period=24,
            rule_kind=RULE_TWO_DAYS,
            day_of_month=15,
            second_day_of_month=DOM_LAST_DAY,
        )
        # The scheduled date before March 15 is the last day of February.
        assert previous_scheduled_before(rule, date(2026, 3, 15)) == date(2026, 2, 28)


class TestAnchorCycleBiweekly:
    """Biweekly 14-day cycle from an anchor date."""

    def test_forward_from_anchor(self) -> None:
        rule = PaySchedule(pay_period=26, rule_kind=RULE_ANCHOR_CYCLE, anchor_date=date(2026, 1, 9))
        assert next_scheduled_on_or_after(rule, date(2026, 1, 9)) == date(2026, 1, 9)
        assert next_scheduled_on_or_after(rule, date(2026, 1, 10)) == date(2026, 1, 23)
        assert next_scheduled_on_or_after(rule, date(2026, 1, 23)) == date(2026, 1, 23)

    def test_year_boundary_rollover(self) -> None:
        rule = PaySchedule(pay_period=26, rule_kind=RULE_ANCHOR_CYCLE, anchor_date=date(2026, 1, 9))
        # 26 biweekly periods = 364 days after 2026-01-09 → 2027-01-08.
        assert next_scheduled_on_or_after(rule, date(2026, 12, 30)) == date(2027, 1, 8)

    def test_reference_before_anchor(self) -> None:
        rule = PaySchedule(pay_period=26, rule_kind=RULE_ANCHOR_CYCLE, anchor_date=date(2026, 1, 9))
        # Cycles extend backwards too: 2025-12-26 is a scheduled date (anchor - 14).
        assert next_scheduled_on_or_after(rule, date(2025, 12, 20)) == date(2025, 12, 26)

    def test_previous_before(self) -> None:
        rule = PaySchedule(pay_period=26, rule_kind=RULE_ANCHOR_CYCLE, anchor_date=date(2026, 1, 9))
        assert previous_scheduled_before(rule, date(2026, 1, 23)) == date(2026, 1, 9)
        assert previous_scheduled_before(rule, date(2026, 1, 9)) == date(2025, 12, 26)


class TestWeekdayAnchorWeekly:
    """Weekly rule on a fixed weekday."""

    def test_next_friday(self) -> None:
        rule = PaySchedule(pay_period=52, rule_kind=RULE_WEEKDAY_ANCHOR, weekday=FRIDAY)
        assert next_scheduled_on_or_after(rule, date(2026, 3, 2)) == date(2026, 3, 6)  # Mon → Fri
        assert next_scheduled_on_or_after(rule, date(2026, 3, 6)) == date(2026, 3, 6)  # on the day

    def test_previous_friday(self) -> None:
        rule = PaySchedule(pay_period=52, rule_kind=RULE_WEEKDAY_ANCHOR, weekday=FRIDAY)
        assert previous_scheduled_before(rule, date(2026, 3, 6)) == date(2026, 2, 27)


class TestPeriodDerivation:
    """The three period-derivation rules against a 3rd-Monday monthly schedule."""

    def test_prior_period_arrears(self) -> None:
        # The default rule. Reference 2026-01-22 → pay 2026-02-16; the prior completed
        # period ends at the previous scheduled date (Jan 19) and starts the day
        # after the one before that (3rd Monday Dec = Dec 15 → start Dec 16).
        result = suggest_pay_dates(_monthly_nth(MONDAY, 3, PERIOD_PRIOR), date(2026, 1, 22))
        assert result.pay_date == date(2026, 2, 16)
        assert result.period_start == date(2025, 12, 16)
        assert result.period_end == date(2026, 1, 19)

    def test_period_ends_on_pay_date(self) -> None:
        result = suggest_pay_dates(
            _monthly_nth(MONDAY, 3, PERIOD_ENDS_ON_PAY_DATE), date(2026, 1, 22)
        )
        assert result.pay_date == date(2026, 2, 16)
        assert result.period_start == date(2026, 1, 20)
        assert result.period_end == date(2026, 2, 16)

    def test_calendar_month(self) -> None:
        result = suggest_pay_dates(
            _monthly_nth(MONDAY, 3, PERIOD_CALENDAR_MONTH), date(2026, 1, 22)
        )
        assert result.pay_date == date(2026, 2, 16)
        assert result.period_start == date(2026, 2, 1)
        assert result.period_end == date(2026, 2, 28)

    def test_pay_date_shifts_off_weekend_period_stays_anchored(self) -> None:
        """G5: a suggested pay date on a weekend/holiday rolls forward to the next
        business day, while the work period stays anchored to the scheduled date."""
        # Day-of-month 15: Feb 15 2026 is a Sunday, so the disbursement shifts to
        # Monday Feb 16, but the period still ends on the scheduled 15th.
        rule = PaySchedule(
            pay_period=12,
            rule_kind=RULE_DAY_OF_MONTH,
            day_of_month=15,
            period_rule=PERIOD_ENDS_ON_PAY_DATE,
        )
        result = suggest_pay_dates(rule, date(2026, 2, 1))
        assert result.pay_date == date(2026, 2, 16)  # Sun 15 → Mon 16
        assert result.period_end == date(2026, 2, 15)  # period anchored to scheduled

    def test_weekly_ends_on_pay_date_is_seven_days(self) -> None:
        rule = PaySchedule(
            pay_period=52,
            rule_kind=RULE_WEEKDAY_ANCHOR,
            weekday=FRIDAY,
            period_rule=PERIOD_ENDS_ON_PAY_DATE,
        )
        result = suggest_pay_dates(rule, date(2026, 3, 2))
        assert result.pay_date == date(2026, 3, 6)
        assert result.period_start == date(2026, 2, 28)  # 7-day period (pay_date - 6)
        assert result.period_end == date(2026, 3, 6)

    def test_biweekly_prior_period_is_fourteen_days_before(self) -> None:
        rule = PaySchedule(
            pay_period=26,
            rule_kind=RULE_ANCHOR_CYCLE,
            anchor_date=date(2026, 1, 9),
            period_rule=PERIOD_PRIOR,
        )
        result = suggest_pay_dates(rule, date(2026, 1, 24))
        assert result.pay_date == date(2026, 2, 6)
        # Prior completed 14-day period ends at the previous scheduled date (Jan 23).
        assert result.period_end == date(2026, 1, 23)
        assert result.period_start == date(2026, 1, 10)


class TestModelValidation:
    """PaySchedule enforces frequency/kind consistency and required anchors."""

    def test_wrong_kind_for_frequency(self) -> None:
        with pytest.raises(ValidationError, match="not valid for a 52"):
            PaySchedule(pay_period=52, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=1)

    def test_nth_weekday_requires_ordinal(self) -> None:
        with pytest.raises(ValidationError, match="ordinal"):
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY)

    def test_anchor_cycle_requires_anchor_date(self) -> None:
        with pytest.raises(ValidationError, match="anchor_date"):
            PaySchedule(pay_period=26, rule_kind=RULE_ANCHOR_CYCLE)

    def test_day_out_of_range(self) -> None:
        with pytest.raises(ValidationError, match="day_of_month"):
            PaySchedule(pay_period=12, rule_kind=RULE_DAY_OF_MONTH, day_of_month=40)

    def test_calendar_month_only_for_monthly(self) -> None:
        with pytest.raises(ValidationError, match="calendar_month"):
            PaySchedule(
                pay_period=52,
                rule_kind=RULE_WEEKDAY_ANCHOR,
                weekday=FRIDAY,
                period_rule=PERIOD_CALENDAR_MONTH,
            )

    def test_unsupported_pay_period(self) -> None:
        with pytest.raises(ValidationError, match="Unsupported pay period"):
            PaySchedule(pay_period=1, rule_kind=RULE_WEEKDAY_ANCHOR, weekday=FRIDAY)
