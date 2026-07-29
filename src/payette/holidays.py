# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Statutory public-holiday calendar and business-day roll-forward.

A single shared source of truth for the public holidays the **Canada Revenue
Agency recognizes** for due-date roll-forward, plus the "next business day" and
"working day" helpers the remittance schedule needs. It is deliberately a
small pure-calendar utility (no I/O, no DB) so it can be reused by a
deferred pay-date shift without a dependency tangle.

Source (cited, not invented)
---------------------------------------
The holiday set and the roll-forward rule are the CRA's, quoted from CRA's
*Public holidays* page and **T4001** (*Employers' Guide — Payroll Deductions and
Remittances*, Rev.25):

    "When a due date falls on a Saturday, Sunday or public holiday recognized by
    the CRA, your payment is considered on time if the CRA receives it … on or
    before the next business day."

    Threshold-2 remittances are due "the third working day (**not counting
    Saturdays, Sundays, or public holidays**) after the end of the [period]."

CRA lists each holiday on its **actual calendar date** (e.g. Boxing Day 2026 is
shown on Saturday Dec 26) and does **not** publish a separate "observed Monday"
substitution — a weekend/holiday collision is resolved solely by advancing the
*due date* to the next business day. This module mirrors that exactly: holidays
sit on their true dates and one uniform roll handles collisions.

Two CRA-listed holidays are regional and carry a :attr:`Holiday.region` flag so a
future Quebec (Revenu Québec) path can filter correctly: **Saint-Jean-Baptiste**
is "(Quebec only)" and the **Civic Holiday** is "(excluding Quebec)". The default
(federal / non-Quebec) view used by the CRA source-deduction due dates includes
the Civic Holiday and excludes Saint-Jean-Baptiste; passing ``for_quebec=True``
swaps them. The national holidays' floating dates are computed from documented
rules (Easter via the Gregorian computus; the Monday-based holidays via weekday
arithmetic) and were validated against CRA's published 2026 dates.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Literal, NamedTuple

HolidayRegion = Literal["national", "quebec_only", "excluding_quebec"]


class Holiday(NamedTuple):
    """One CRA-recognized public holiday on a specific calendar date.

    Attributes:
        name: The holiday's name (English).
        day: Its actual calendar date that year (CRA lists true dates, not
            observed substitutes).
        region: ``"national"``, ``"quebec_only"`` (Saint-Jean-Baptiste), or
            ``"excluding_quebec"`` (the Civic Holiday).
    """

    name: str
    day: date
    region: HolidayRegion


def easter_sunday(year: int) -> date:
    """Return Western (Gregorian) Easter Sunday for ``year``.

    Uses the Anonymous Gregorian algorithm (Meeus/Jones/Butcher). Good Friday and
    Easter Monday — the only CRA holidays that are not a fixed date or a simple
    weekday rule — are derived from this.
    """
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    lg = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * lg) // 451
    month = (h + lg - 7 * m + 114) // 31
    day = ((h + lg - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the ``n``-th ``weekday`` (Mon=0) of ``month`` in ``year``."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _victoria_day(year: int) -> date:
    """Return Victoria Day — the Monday preceding May 25 (i.e. in May 18-24)."""
    anchor = date(year, 5, 24)
    return anchor - timedelta(days=anchor.weekday())  # back up to Monday


def holidays(year: int) -> list[Holiday]:
    """Return every CRA-recognized public holiday for ``year`` (with region flags).

    Order follows CRA's *Public holidays* page. Floating dates are computed; the
    result was validated against CRA's published 2026 list.
    """
    easter = easter_sunday(year)
    return [
        Holiday("New Year's Day", date(year, 1, 1), "national"),
        Holiday("Good Friday", easter - timedelta(days=2), "national"),
        Holiday("Easter Monday", easter + timedelta(days=1), "national"),
        Holiday("Victoria Day", _victoria_day(year), "national"),
        Holiday("Saint-Jean-Baptiste Day", date(year, 6, 24), "quebec_only"),
        Holiday("Canada Day", date(year, 7, 1), "national"),
        Holiday("Civic Holiday", _nth_weekday(year, 8, 0, 1), "excluding_quebec"),
        Holiday("Labour Day", _nth_weekday(year, 9, 0, 1), "national"),
        Holiday("National Day for Truth and Reconciliation", date(year, 9, 30), "national"),
        Holiday("Thanksgiving Day", _nth_weekday(year, 10, 0, 2), "national"),
        Holiday("Remembrance Day", date(year, 11, 11), "national"),
        Holiday("Christmas Day", date(year, 12, 25), "national"),
        Holiday("Boxing Day", date(year, 12, 26), "national"),
    ]


def holiday_dates(year: int, *, for_quebec: bool = False) -> frozenset[date]:
    """Return the recognized holiday dates for ``year`` in the applicable view.

    The default (federal / non-Quebec) view keeps the national holidays plus the
    Civic Holiday and drops Saint-Jean-Baptiste; ``for_quebec=True`` keeps
    Saint-Jean-Baptiste and drops the Civic Holiday (for the Revenu Québec path).
    """
    keep_regional: HolidayRegion = "quebec_only" if for_quebec else "excluding_quebec"
    return frozenset(h.day for h in holidays(year) if h.region in ("national", keep_regional))


def is_business_day(day: date, *, for_quebec: bool = False) -> bool:
    """Return whether ``day`` is a business day (not a weekend or CRA holiday)."""
    if day.weekday() >= 5:  # Saturday (5) or Sunday (6)
        return False
    return day not in holiday_dates(day.year, for_quebec=for_quebec)


def next_business_day(day: date, *, for_quebec: bool = False) -> date:
    """Return ``day`` if it is a business day, else the next business day.

    This is the CRA "next business day" roll-forward applied to any statutory due
    date that lands on a weekend or recognized public holiday.
    """
    result = day
    while not is_business_day(result, for_quebec=for_quebec):
        result += timedelta(days=1)
    return result


def add_working_days(start: date, count: int, *, for_quebec: bool = False) -> date:
    """Return the date ``count`` working days **after** ``start``.

    Working days exclude Saturdays, Sundays, and CRA-recognized public holidays
    (T4001's Threshold-2 wording). ``start`` itself is not counted; the result is
    always a business day. ``count`` must be ≥ 1.
    """
    if count < 1:
        raise ValueError("count must be a positive number of working days")
    result = start
    remaining = count
    while remaining > 0:
        result += timedelta(days=1)
        if is_business_day(result, for_quebec=for_quebec):
            remaining -= 1
    return result
