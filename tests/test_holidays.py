"""Tests for the shared CRA public-holiday calendar.

Dates are checked against CRA's published 2026 *Public holidays* list; the
business-day and working-day helpers exercise the T4001 roll-forward rules.
"""

from __future__ import annotations

from datetime import date

import pytest

from payette.holidays import (
    add_working_days,
    easter_sunday,
    holiday_dates,
    holidays,
    is_business_day,
    next_business_day,
)


@pytest.mark.parametrize(
    ("year", "expected"),
    [
        (2024, date(2024, 3, 31)),
        (2025, date(2025, 4, 20)),
        (2026, date(2026, 4, 5)),
    ],
)
def test_easter_sunday(year: int, expected: date) -> None:
    assert easter_sunday(year) == expected


def test_holidays_2026_match_cra_published_dates() -> None:
    by_name = {h.name: h.day for h in holidays(2026)}
    assert by_name["New Year's Day"] == date(2026, 1, 1)
    assert by_name["Good Friday"] == date(2026, 4, 3)
    assert by_name["Easter Monday"] == date(2026, 4, 6)
    assert by_name["Victoria Day"] == date(2026, 5, 18)
    assert by_name["Saint-Jean-Baptiste Day"] == date(2026, 6, 24)
    assert by_name["Canada Day"] == date(2026, 7, 1)
    assert by_name["Civic Holiday"] == date(2026, 8, 3)
    assert by_name["Labour Day"] == date(2026, 9, 7)
    assert by_name["National Day for Truth and Reconciliation"] == date(2026, 9, 30)
    assert by_name["Thanksgiving Day"] == date(2026, 10, 12)
    assert by_name["Remembrance Day"] == date(2026, 11, 11)
    assert by_name["Christmas Day"] == date(2026, 12, 25)
    assert by_name["Boxing Day"] == date(2026, 12, 26)


def test_default_view_excludes_saint_jean_includes_civic() -> None:
    federal = holiday_dates(2026)
    assert date(2026, 8, 3) in federal  # Civic Holiday (excluding Quebec)
    assert date(2026, 6, 24) not in federal  # Saint-Jean-Baptiste (Quebec only)


def test_quebec_view_includes_saint_jean_excludes_civic() -> None:
    quebec = holiday_dates(2026, for_quebec=True)
    assert date(2026, 6, 24) in quebec
    assert date(2026, 8, 3) not in quebec


def test_is_business_day() -> None:
    assert is_business_day(date(2026, 2, 17)) is True  # Tuesday
    assert is_business_day(date(2026, 2, 14)) is False  # Saturday
    assert is_business_day(date(2026, 7, 1)) is False  # Canada Day
    assert is_business_day(date(2026, 12, 25)) is False  # Christmas


def test_next_business_day_rolls_weekend_and_holiday() -> None:
    # Feb 15 2026 is a Sunday → Monday Feb 16.
    assert next_business_day(date(2026, 2, 15)) == date(2026, 2, 16)
    # Christmas Fri Dec 25 → skip Fri holiday, Sat 26 (Boxing Day), Sun 27 → Mon 28.
    assert next_business_day(date(2026, 12, 25)) == date(2026, 12, 28)
    # A plain business day is returned unchanged.
    assert next_business_day(date(2026, 3, 3)) == date(2026, 3, 3)


def test_add_working_days_skips_weekends_and_holidays() -> None:
    # Threshold-2: 3rd working day after Mar 7 2026 (a Saturday) → Wed Mar 11.
    assert add_working_days(date(2026, 3, 7), 3) == date(2026, 3, 11)
    # 3rd working day after Mar 31 2026 (Tue) → Tue Apr 7 (Apr 3 Good Friday, Apr 6
    # Easter Monday are skipped).
    assert add_working_days(date(2026, 3, 31), 3) == date(2026, 4, 7)


def test_add_working_days_requires_positive_count() -> None:
    with pytest.raises(ValueError, match="positive"):
        add_working_days(date(2026, 3, 3), 0)
