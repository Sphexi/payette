# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Record of Employment (ROE) domain models.

Typed, validated representations of a Service Canada **Record of Employment** and
its per-pay-period insurable-earnings breakdown (block 15C). A ROE is a Service
Canada artifact — a different format and portal from the CRA T4. The
block numbers, reason codes, pay-period types, and the number of pay periods to
report are confirmed against Service Canada's *"How to complete the Record of
Employment"* guide and the *ROE Web User Requirements* (Appendix D — the bulk
payroll-extract XML layout); no invented blocks or codes.

The SIN legitimately appears on a ROE (block 8) — a ROE is one of the artifacts
it belongs on. Banking details never appear. All monetary values are
:class:`~decimal.Decimal`. The models are frozen: a validated ROE is
immutable; edits build a new instance.

v1 covers the standard single-ROE case (Rule: amendments / multiple concurrent
ROEs are future work). The block-17 separation payments modelled here are the
common scalar cases (17A vacation pay, 17B statutory-holiday pay, a single 17C
"other monies" total); the full multi-typed 17C code list is future work.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator

from payette.models.validators import finite_money, normalize_sin

# ── Block 16: reason for issuing this ROE ─────────────────────────────────────
# The single-letter reason categories from Service Canada's Block 16 guidance.
# The bulk-XML (ROE SAT) form appends a two-digit sub-reason; the base code for a
# category is ``"{letter}00"`` (e.g. ``A00``), which is what :func:`sat_reason_code`
# returns. Expanded sub-reasons (A01, N02, …) are future work.
ROE_REASON_CODES: dict[str, str] = {
    "A": "Shortage of work / End of contract or season",
    "B": "Strike or lockout",
    "D": "Illness or injury",
    "E": "Quit",
    "F": "Maternity",
    "G": "Retirement",
    "H": "Work-sharing",
    "J": "Apprentice training",
    "K": "Other",
    "M": "Dismissal",
    "N": "Leave of absence",
    "P": "Parental",
}

# Block 16 code ``K`` (Other) is the one category that always requires a Block 18
# comment to explain the reason (Service Canada rule); every other code may omit it.
REASON_REQUIRES_COMMENT = "K"

# ── Block 6: pay-period type, keyed by CRA pay-period frequency (periods/year) ─
ROE_PAY_PERIOD_TYPES: dict[int, str] = {
    52: "Weekly",
    26: "Biweekly",
    24: "Semi-monthly",
    12: "Monthly",
}

# Block 15C: the maximum number of consecutive pay periods to report, by pay-period
# type (Service Canada). Block 15A (total insurable hours) uses the same window:
# if the employee worked more than this many periods, only the most recent this-many
# are used. Weekly 53, biweekly 27, semi-monthly 25, monthly 13.
ROE_MAX_PAY_PERIODS: dict[int, int] = {
    52: 53,
    26: 27,
    24: 25,
    12: 13,
}

# Block 20: communication-preference / language codes accepted by ROE Web.
ROE_LANGUAGES = ("E", "F")


def sat_reason_code(letter: str) -> str:
    """Return the base ROE SAT (bulk-XML) reason code for a Block 16 letter.

    The bulk payroll-extract expresses Block 16 as a three-character code — the
    category letter plus a two-digit sub-reason. The base ("no specific
    sub-reason") code is ``"{letter}00"``. Raises for an unknown letter.
    """
    code = letter.strip().upper()
    if code not in ROE_REASON_CODES:
        raise ValueError(f"Unknown ROE reason code {letter!r}")
    return f"{code}00"


class RoePayPeriod(BaseModel):
    """One pay period's insurable earnings (and hours) for ROE block 15C.

    ``period_number`` is 1-based with 1 being the most recent pay period — the one
    that contains the block-11 last-day-for-which-paid. The model is frozen.

    Attributes:
        period_number: 1-based index; 1 = most recent period.
        period_end: The pay period's ending date (for readability/audit), or ``None``.
        insurable_earnings: Block 15C insurable earnings for this period.
        insurable_hours: Insurable hours in this period (audit), or ``None`` when
            not recorded (e.g. salaried lines predating hours retention).
    """

    model_config = ConfigDict(frozen=True)

    period_number: int
    period_end: date | None = None
    insurable_earnings: Decimal
    insurable_hours: Decimal | None = None

    @field_validator("period_number")
    @classmethod
    def _period_number_positive(cls, value: int) -> int:
        """Reject a non-positive period number."""
        if value < 1:
            raise ValueError("period_number must be >= 1 (1 = most recent period)")
        return value

    @field_validator("insurable_earnings", mode="before")
    @classmethod
    def _earnings_money(cls, value: object) -> Decimal:
        """Coerce block-15C earnings to a finite, non-negative Decimal."""
        amount = finite_money(value)
        if amount < 0:
            raise ValueError("insurable_earnings must not be negative")
        return amount

    @field_validator("insurable_hours", mode="before")
    @classmethod
    def _hours_non_negative(cls, value: object) -> Decimal | None:
        """Coerce hours to a finite, non-negative Decimal; ``None`` passes through."""
        if value is None:
            return None
        amount = finite_money(value)
        if amount < 0:
            raise ValueError("insurable_hours must not be negative")
        return amount


class RoeData(BaseModel):
    """A fully-assembled, validated Record of Employment ready to serialize.

    Combines the employer (issuer) identity, the employee identity, the figures
    computed from pay-run history, and the operator-supplied blocks (reason,
    dates, occupation, separation payments, comment). Consumed by both the
    human-readable data-entry sheet (:mod:`payette.output.roe`) and the bulk-XML
    serializer (:mod:`payette.output.roe_xml`). The model is frozen.

    All amounts are :class:`~decimal.Decimal`, validated finite and non-negative
    at construction, so an invalid figure fails loudly here rather than in the
    rendered artifact. The SIN (block 8) is validated and legitimately carried.

    Attributes:
        employer_name: Block 4 — employer legal/operating name.
        employer_address: Block 4 — employer address (single presentational string).
        payroll_account: Block 5 — CRA payroll account number (BN15), or ``None``.
        payroll_reference: Block 3 — employer payroll reference number, or ``None``.
        employee_sin: Block 8 — employee SIN (canonical nine digits).
        employee_first_name: Block 9 — given name.
        employee_last_name: Block 9 — surname.
        employee_middle_name: Block 9 — middle name/initial, or ``None``.
        employee_address: Block 9 — employee address (single presentational string).
        pay_period_type: Block 6 — one of :data:`ROE_PAY_PERIOD_TYPES` values.
        first_day_worked: Block 10 — first day worked.
        last_day_paid: Block 11 — last day for which paid.
        final_pay_period_end: Block 12 — final pay period ending date.
        occupation: Block 13 — occupation/title, or ``None``.
        expected_recall_date: Block 14 — expected date of recall, or ``None``.
        total_insurable_hours: Block 15A — total insurable hours.
        total_insurable_earnings: Block 15B — total insurable earnings.
        pay_periods: Block 15C — per-pay-period insurable earnings (period 1 first).
        reason_code: Block 16 — reason letter (a key of :data:`ROE_REASON_CODES`).
        vacation_pay: Block 17A — vacation pay, or ``None``.
        stat_holiday_pay: Block 17B — statutory-holiday pay, or ``None``.
        other_monies: Block 17C — other monies total, or ``None``.
        comment: Block 18 — comment (required when ``reason_code`` is ``K``).
        final_earnings: Insurable earnings in the final pay period (period 1).
        serial_number: Block 1 — the ROE serial number (assigned by Service Canada
            for a printed ROE; ``None`` for a new bulk-filed ROE).
        language: Block 20 — communication preference, ``E`` or ``F``.
        issuer_name: Block 22 — name of the issuer certifying the ROE, or ``None``.
        issuer_phone: Block 21 — issuer telephone number, or ``None``.
    """

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    # Employer / issuer identity
    employer_name: str
    employer_address: str | None = None
    payroll_account: str | None = None
    payroll_reference: str | None = None

    # Employee identity
    employee_sin: str
    employee_first_name: str
    employee_last_name: str
    employee_middle_name: str | None = None
    employee_address: str | None = None

    # Computed / entered blocks
    pay_period_type: str
    first_day_worked: date
    last_day_paid: date
    final_pay_period_end: date
    occupation: str | None = None
    expected_recall_date: date | None = None
    total_insurable_hours: Decimal
    total_insurable_earnings: Decimal
    pay_periods: tuple[RoePayPeriod, ...]
    reason_code: str
    vacation_pay: Decimal | None = None
    stat_holiday_pay: Decimal | None = None
    other_monies: Decimal | None = None
    comment: str | None = None
    final_earnings: Decimal
    serial_number: str | None = None
    language: str = "E"
    issuer_name: str | None = None
    issuer_phone: str | None = None

    @field_validator("employee_sin")
    @classmethod
    def _valid_sin(cls, value: str) -> str:
        """Validate and canonicalise the SIN (block 8); error message carries no digits."""
        return normalize_sin(value)

    @field_validator("reason_code")
    @classmethod
    def _valid_reason(cls, value: str) -> str:
        """Reject a Block 16 reason letter outside the known set."""
        code = value.strip().upper()
        if code not in ROE_REASON_CODES:
            raise ValueError(
                f"Unknown ROE reason code {value!r}; expected one of "
                f"{', '.join(sorted(ROE_REASON_CODES))}"
            )
        return code

    @field_validator("pay_period_type")
    @classmethod
    def _valid_pay_period_type(cls, value: str) -> str:
        """Reject a Block 6 pay-period type outside the supported set."""
        allowed = set(ROE_PAY_PERIOD_TYPES.values())
        if value not in allowed:
            raise ValueError(
                f"Unsupported pay-period type {value!r}; expected one of "
                f"{', '.join(sorted(allowed))}"
            )
        return value

    @field_validator("language")
    @classmethod
    def _valid_language(cls, value: str) -> str:
        """Reject a Block 20 language outside ``E``/``F``."""
        code = value.strip().upper()
        if code not in ROE_LANGUAGES:
            raise ValueError(f"language must be one of {', '.join(ROE_LANGUAGES)}")
        return code

    @field_validator(
        "total_insurable_hours",
        "total_insurable_earnings",
        "final_earnings",
        mode="before",
    )
    @classmethod
    def _required_money(cls, value: object) -> Decimal:
        """Coerce a required amount/quantity to a finite, non-negative Decimal."""
        amount = finite_money(value)
        if amount < 0:
            raise ValueError("amount must not be negative")
        return amount

    @field_validator(
        "vacation_pay",
        "stat_holiday_pay",
        "other_monies",
        mode="before",
    )
    @classmethod
    def _optional_money(cls, value: object) -> Decimal | None:
        """Coerce an optional separation payment to a finite, non-negative Decimal."""
        if value is None:
            return None
        amount = finite_money(value)
        if amount < 0:
            raise ValueError("separation payment must not be negative")
        return amount

    @field_validator("pay_periods")
    @classmethod
    def _periods_ordered(cls, value: tuple[RoePayPeriod, ...]) -> tuple[RoePayPeriod, ...]:
        """Require at least one period, numbered consecutively from 1 (most recent)."""
        if not value:
            raise ValueError("a ROE must report at least one pay period (block 15C)")
        for index, period in enumerate(value, start=1):
            if period.period_number != index:
                raise ValueError(
                    "block 15C pay periods must be numbered consecutively from 1 "
                    "(period 1 = most recent)"
                )
        return value

    @field_validator("comment")
    @classmethod
    def _comment_stripped(cls, value: str | None) -> str | None:
        """Normalise an empty comment to ``None``."""
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    def model_post_init(self, _context: object) -> None:
        """Cross-field checks: dates ordered, and the block-18 comment rule.

        Block 16 code ``K`` (Other) always requires a Block 18 comment (Service
        Canada). First-day-worked must not fall after the last-day-paid.
        """
        if self.first_day_worked > self.last_day_paid:
            raise ValueError(
                "block 10 (first day worked) must not be after block 11 (last day paid)"
            )
        if self.reason_code == REASON_REQUIRES_COMMENT and not self.comment:
            raise ValueError(
                "block 16 reason 'K' (Other) requires a block 18 comment explaining the reason"
            )
