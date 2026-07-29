# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Pay-schedule rule domain model.

A **per-pay-frequency** rule that lets the *New Pay Run* dialog pre-fill the next
suggested pay date and period bounds. One rule per frequency in use (weekly 52 /
biweekly 26 / semi-monthly 24 / monthly 12), stored one row per frequency in the
``pay_schedule`` table. This module owns the typed, validated view of that row.

This is **dates only** — no money, no ``Decimal`` (there are no monetary values
here). The pure date arithmetic that turns a
rule into concrete dates lives in :mod:`payette.schedule`; this model only carries
and validates the rule's parameters.

Rule kinds (one valid kind per frequency)
-----------------------------------------
* ``nth_weekday`` (monthly)   — ``weekday`` + ``ordinal`` (1-4 or *last*). "3rd Monday".
* ``day_of_month`` (monthly)  — ``day_of_month`` (1-31, *last day*, or *last business day*).
* ``two_days`` (semi-monthly) — ``day_of_month`` + ``second_day_of_month`` (fixed
  calendar days; the second may be *last day* / *last business day*). "15th + last".
* ``anchor_cycle`` (biweekly) — ``anchor_date``; repeats every 14 days from it.
* ``weekday_anchor`` (weekly) — ``weekday``; every week on that weekday.

Period-derivation rule (how Period start/end relate to the pay date)
--------------------------------------------------------------------
* ``prior_period`` (**default**, arrears) — the completed period immediately before
  the pay date (a one-cycle pay lag).
* ``period_ends_on_pay_date`` — the period that ends on the pay date.
* ``calendar_month`` (monthly only) — the calendar month the pay date falls in.

Sentinel encodings kept inside the nullable integer columns named in the scope
(``ordinal`` / ``day_of_month`` / ``second_day_of_month``) so no extra columns are
needed:

* ``ordinal`` — ``1``-``4`` for the nth weekday, :data:`ORDINAL_LAST` (``-1``) for *last*.
* a day-of-month value — ``1``-``31`` for a fixed day, :data:`DOM_LAST_DAY` (``-1``)
  for the last calendar day, :data:`DOM_LAST_BUSINESS_DAY` (``-2``) for the last
  business day of the month.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, model_validator

# The four supported pay-period frequencies (periods/year). Mirrors
# ``SUPPORTED_PAY_PERIODS`` in the engine boundary, restated here to avoid a
# needless import cycle for a small constant tuple.
SUPPORTED_PAY_PERIODS: tuple[int, ...] = (52, 26, 24, 12)

# Rule kinds. Each maps to exactly one frequency (see RULE_KINDS_BY_PERIOD).
RULE_NTH_WEEKDAY = "nth_weekday"
RULE_DAY_OF_MONTH = "day_of_month"
RULE_TWO_DAYS = "two_days"
RULE_ANCHOR_CYCLE = "anchor_cycle"
RULE_WEEKDAY_ANCHOR = "weekday_anchor"
RULE_KINDS: tuple[str, ...] = (
    RULE_NTH_WEEKDAY,
    RULE_DAY_OF_MONTH,
    RULE_TWO_DAYS,
    RULE_ANCHOR_CYCLE,
    RULE_WEEKDAY_ANCHOR,
)

# Which rule kinds are valid for each frequency. A pay run already covers a single
# frequency, so a rule is scoped one-to-one onto a frequency.
RULE_KINDS_BY_PERIOD: dict[int, tuple[str, ...]] = {
    12: (RULE_NTH_WEEKDAY, RULE_DAY_OF_MONTH),
    24: (RULE_TWO_DAYS,),
    26: (RULE_ANCHOR_CYCLE,),
    52: (RULE_WEEKDAY_ANCHOR,),
}

# Period-derivation rules.
PERIOD_ENDS_ON_PAY_DATE = "period_ends_on_pay_date"
PERIOD_CALENDAR_MONTH = "calendar_month"
PERIOD_PRIOR = "prior_period"
PERIOD_RULES: tuple[str, ...] = (PERIOD_ENDS_ON_PAY_DATE, PERIOD_CALENDAR_MONTH, PERIOD_PRIOR)
# Default: pay in arrears — the prior completed period.
DEFAULT_PERIOD_RULE = PERIOD_PRIOR
# ``calendar_month`` is only meaningful for a monthly (12) frequency.
CALENDAR_MONTH_PERIODS: tuple[int, ...] = (12,)

# Sentinel for the "last" ordinal in an nth-weekday rule.
ORDINAL_LAST = -1
# Sentinels for the special day-of-month anchors (stored in the day columns).
DOM_LAST_DAY = -1
DOM_LAST_BUSINESS_DAY = -2

# Python's ``date.weekday()`` convention: Monday = 0 … Sunday = 6.
WEEKDAY_NAMES: tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


class PaySchedule(BaseModel):
    """One frequency's pay-schedule rule (one ``pay_schedule`` row).

    Frozen: an edit builds a new instance. Only the columns relevant to the rule
    kind are set; the rest stay ``None``. A ``model_validator`` enforces that the
    rule kind matches the frequency and that the anchors required by that kind are
    present and in range, so an invalid rule can never reach the date engine.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        pay_period: The frequency this rule governs (52/26/24/12); UNIQUE per row.
        rule_kind: One of :data:`RULE_KINDS`, valid for ``pay_period``.
        weekday: Monday=0…Sunday=6 (``nth_weekday`` / ``weekday_anchor``); else ``None``.
        ordinal: 1-4 or :data:`ORDINAL_LAST` (``nth_weekday``); else ``None``.
        day_of_month: 1-31, :data:`DOM_LAST_DAY`, or :data:`DOM_LAST_BUSINESS_DAY`
            (``day_of_month`` / first anchor of ``two_days``); else ``None``.
        second_day_of_month: the second ``two_days`` anchor (same encoding); else ``None``.
        anchor_date: the cycle anchor (``anchor_cycle``); else ``None``.
        period_rule: how Period start/end derive from the pay date; one of
            :data:`PERIOD_RULES` (default :data:`DEFAULT_PERIOD_RULE`).
        active: whether the rule is applied (an inactive rule is ignored, like none).
        created_at: creation timestamp (UTC ISO-8601), or ``None`` before insertion.
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    pay_period: int
    rule_kind: str
    weekday: int | None = None
    ordinal: int | None = None
    day_of_month: int | None = None
    second_day_of_month: int | None = None
    anchor_date: date | None = None
    period_rule: str = DEFAULT_PERIOD_RULE
    active: bool = True
    created_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_rule(self) -> PaySchedule:
        """Enforce frequency/kind consistency and the anchors each kind requires."""
        if self.pay_period not in SUPPORTED_PAY_PERIODS:
            raise ValueError(
                f"Unsupported pay period {self.pay_period!r}; supported: "
                f"{', '.join(str(p) for p in SUPPORTED_PAY_PERIODS)}"
            )
        allowed = RULE_KINDS_BY_PERIOD[self.pay_period]
        if self.rule_kind not in allowed:
            raise ValueError(
                f"rule_kind {self.rule_kind!r} is not valid for a {self.pay_period}/year "
                f"frequency; expected one of {', '.join(allowed)}"
            )
        if self.period_rule not in PERIOD_RULES:
            raise ValueError(f"period_rule must be one of {', '.join(PERIOD_RULES)}")
        if (
            self.period_rule == PERIOD_CALENDAR_MONTH
            and self.pay_period not in CALENDAR_MONTH_PERIODS
        ):
            raise ValueError(
                "period_rule 'calendar_month' is only valid for a monthly (12) frequency"
            )

        if self.rule_kind == RULE_NTH_WEEKDAY:
            self._require_weekday()
            self._require_ordinal()
        elif self.rule_kind == RULE_DAY_OF_MONTH:
            self._require_day(self.day_of_month, "day_of_month")
        elif self.rule_kind == RULE_TWO_DAYS:
            self._require_day(self.day_of_month, "day_of_month")
            self._require_day(self.second_day_of_month, "second_day_of_month")
        elif self.rule_kind == RULE_ANCHOR_CYCLE:
            if self.anchor_date is None:
                raise ValueError("anchor_cycle rule requires an anchor_date")
        elif self.rule_kind == RULE_WEEKDAY_ANCHOR:
            self._require_weekday()
        return self

    def _require_weekday(self) -> None:
        if self.weekday is None or not 0 <= self.weekday <= 6:
            raise ValueError(f"{self.rule_kind} rule requires weekday 0 (Monday) - 6 (Sunday)")

    def _require_ordinal(self) -> None:
        if self.ordinal is None or not (1 <= self.ordinal <= 4 or self.ordinal == ORDINAL_LAST):
            raise ValueError("nth_weekday rule requires ordinal 1-4 or -1 (last)")

    @staticmethod
    def _require_day(value: int | None, field: str) -> None:
        if value is None or not (
            1 <= value <= 31 or value in (DOM_LAST_DAY, DOM_LAST_BUSINESS_DAY)
        ):
            raise ValueError(f"{field} must be 1-31, -1 (last day), or -2 (last business day)")

    @classmethod
    def from_row(cls, row: sqlite3.Row | Mapping[str, object]) -> PaySchedule:
        """Build a :class:`PaySchedule` from a ``pay_schedule`` result row.

        Converts the SQLite storage forms (``active`` as 0/1, ``anchor_date`` as
        ISO TEXT) into the typed fields.
        """
        data = dict(row)
        if data.get("anchor_date") is not None:
            data["anchor_date"] = date.fromisoformat(str(data["anchor_date"]))
        if data.get("active") is not None:
            data["active"] = bool(data["active"])
        return cls(**data)
