# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The employee profile domain model.

Defines the Pydantic v2 :class:`Employee` model mirroring the ``employee``
table: identity, sensitive PII (SIN, date of birth), address/contact, the
payroll parameters that drive the calculation engine (province of employment,
pay period/rate/type, TD1 federal + provincial claim codes, additional tax, RPP
and union defaults), employment lifecycle (hire/termination/status), and the
payment method plus EFT banking details.

Sensitive-PII discipline
-------------------------------------------
:attr:`Employee.sin`, :attr:`Employee.date_of_birth`, and the ``bank_*`` fields
are sensitive and **must never be logged**. This model holds them as ordinary
fields for persistence and form round-tripping; the logging layer
(:mod:`payette.logging`) redacts them defensively, but callers must still keep
them out of log calls. The SIN is validated (nine digits + Luhn check) via
:func:`payette.models.validators.normalize_sin`, whose errors never echo the
value.

All monetary fields are :class:`~decimal.Decimal`; the ``money`` columns
are stored as canonical decimal TEXT and coerced back on read.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from payette.engine.interface import SUPPORTED_PAY_PERIODS, SUPPORTED_PROVINCES
from payette.models.validators import finite_money, normalize_sin, parse_money

# Allowed enum-like values, matching the CHECK constraints in the schema.
PAY_TYPES: tuple[str, ...] = ("salary", "hourly")
EMPLOYEE_STATUSES: tuple[str, ...] = ("active", "terminated")
PAYMENT_METHODS: tuple[str, ...] = ("eft", "cheque")

# CPP/QPP exemption reason. Replaces the bare ``cpp_exempt`` boolean
# so the exemption drives BOTH the per-period calculation (zero the pensionable base)
# and the T4 box 28 indicator — the two were previously inconsistent (box 28 only,
# never the period calc). ``none`` = contributes normally; ``age`` = the CPP 18/70
# age rule, handled automatically from the date of birth (informational — it does
# NOT force box 28 or zero the period, it is fully covered by the ``PM`` month
# proration); ``cpt30_election`` = the employee filed Form CPT30 to stop contributing
# (T4127 PM proration + effective-date handling); ``excluded_employment`` /``other`` =
# a full-year statutory exemption (CPP excluded-employment rules, T4001).
CPP_EXEMPT_REASONS: tuple[str, ...] = (
    "none",
    "age",
    "cpt30_election",
    "excluded_employment",
    "other",
)

# EI exemption reason. Replaces the bare ``ei_exempt`` boolean. Every
# non-``none`` reason is a full-year exemption that zeroes insurable earnings for the
# whole year (EI insurability rules, T4001): ``controlling_shareholder`` = a person
# controlling more than 40% of the corporation's voting shares; ``non_arms_length`` =
# non-arm's-length employment deemed not insurable; ``excluded_employment`` /``other``
# = other excluded employment.
EI_EXEMPT_REASONS: tuple[str, ...] = (
    "none",
    "controlling_shareholder",
    "non_arms_length",
    "excluded_employment",
    "other",
)

# T4 box 45 — employer-offered dental benefits (CRA T4 spec / RC4120). Mandatory
# reporting for 2023 and subsequent years: for each employee, the code describing
# who was eligible on December 31 to access dental coverage the employer offered.
# Codes 1-5 with their CRA meanings; ``None`` means "not yet recorded" (the T4
# filing path refuses to emit a slip until the operator sets it — no silent
# default, since assuming "1 = not eligible" could misstate a real filing).
DENTAL_BENEFIT_CODES: dict[int, str] = {
    1: "Not eligible to access any dental care insurance or coverage",
    2: "Payee only",
    3: "Payee, spouse and dependent children",
    4: "Payee and their spouse",
    5: "Payee and their dependent children",
}

# T4 box 29 — employment code for a special-worker category. Codes and meanings
# confirmed against CRA RC4120 Rev.25 "Box 29 — Employment code";
# ``None`` (the default) means standard employment and the box is left blank —
# ``empt_cd`` is emitted only when a code is set (no silent default). The XSD
# type is ``range11to17Type`` (per the CRA T4 XML schema).
EMPLOYMENT_CODES: dict[int, str] = {
    11: "Placement or employment agency workers",
    12: "Taxi drivers or drivers of other passenger-carrying vehicles",
    13: "Barbers and hairdressers",
    14: "Withdrawal from a prescribed salary deferral arrangement plan",
    15: "Seasonal Agricultural Workers Program",
    16: "Detached employee - Social security agreement",
    17: "Fishers - Self-employed",
}

# Employment codes for which RC4120 requires box 14 (employment income) to be
# **blank** unconditionally: the worker's remuneration is reported elsewhere
# (via Other Information / a different box), not in box 14. RC4120 "Box 29":
# "Do not fill in box 14 … if you are using employment code 11, 12, 13, 16, or
# 17." Code 16 (detached employee) blanks box 14 only in the narrow case where
# the employer pays CPP on their behalf and *no other income is reported*, so it
# is treated as conditional and excluded from the hard contradiction guard —
# only the unconditional set {11, 12, 13, 17} is enforced here.
BLANK_BOX14_CODES: frozenset[int] = frozenset({11, 12, 13, 17})


class Employee(BaseModel):
    """A single employee's full profile (one ``employee`` row).

    Mirrors the ``employee`` table. The model is frozen: edits build a fresh
    instance rather than mutating one in place. ``id`` is ``None`` for an
    employee not yet persisted and set to the assigned primary key after insert.

    Attributes:
        id: Database primary key, or ``None`` before the row is inserted.
        employee_number: Operator-assigned unique employee number/code.
        first_name: Given name (required).
        middle_name: Middle name, if any.
        last_name: Surname (required).
        sin: Social Insurance Number — sensitive PII, validated to nine digits
            plus Luhn check and stored canonically; **never logged**.
        date_of_birth: Date of birth — sensitive PII; drives CPP age rules;
            **never logged**.
        address_line1: Address line 1.
        address_line2: Address line 2.
        city: City.
        province: Address province/territory (free text; may be foreign).
        postal_code: Postal/ZIP code.
        country: Country (defaults to ``"CA"``).
        email: Email address.
        phone: Phone number.
        department: Department / cost-centre label or code (free text; no engine or
            tax effect). Used only to group the employer cost-of-labour report;
            ``None`` when the employee is unassigned.
        province_of_employment: Province/territory of employment; one of
            :data:`~payette.engine.interface.SUPPORTED_PROVINCES` (drives which
            provincial tax formulas apply).
        pay_period: Pay-period frequency (periods/year); one of
            :data:`~payette.engine.interface.SUPPORTED_PAY_PERIODS`.
        pay_rate: Pay rate (salary per period or hourly rate), ``Decimal`` ≥ 0.
        pay_type: ``"salary"`` or ``"hourly"``.
        td1_federal_claim_code: Federal TD1 claim code, 0-10.
        td1_provincial_claim_code: Provincial TD1 claim code, 0-10.
        additional_tax: Additional tax to withhold per period, ``Decimal`` ≥ 0.
        rpp_default: Default registered contribution per period reducing tax at
            source (factor ``F`` — RPP and/or group RRSP; only the RPP part is T4
            box 20, see :attr:`group_rrsp_default`).
        group_rrsp_default: Default portion of :attr:`rpp_default` that is a group
            RRSP (excluded from T4 box 20 per RC4120); ``≤ rpp_default``.
        charitable_donations_default: Default payroll-deducted charitable donation
            per period (T4 box 46).
        union_dues_default: Default union dues per period.
        cpp_exempt_reason: Why the employee is exempt from CPP/QPP, one of
            :data:`CPP_EXEMPT_REASONS`. Drives both the per-period calculation
            (a full-year exemption zeroes pensionable earnings; a CPT30 election
            prorates by :attr:`cpt30_effective_date`) and the T4 box 28 indicator.
            ``age`` is informational only (the 18/70 rule is applied automatically
            from :attr:`date_of_birth`).
        ei_exempt_reason: Why the employee is exempt from EI, one of
            :data:`EI_EXEMPT_REASONS`. Any non-``none`` reason is full-year: it
            zeroes insurable earnings and reports the T4 box 28 EI indicator.
        cpt30_effective_date: For ``cpp_exempt_reason == "cpt30_election"``, the
            date the election takes effect (the first day of the month after the
            employee signs Form CPT30 Part C). CPP stops from this date; the months
            before it are the contributory months (T4127 ``PM`` proration). ``None``
            for any other reason, or for a CPT30 election in effect the whole year.
        prescribed_zone_deduction: Annual prescribed-zone (northern) deduction from
            the employee's TD1 "Deduction for living in a prescribed zone" (T4127
            factor ``HD``), ``Decimal`` ≥ 0. Reduces income tax at source.
        authorized_annual_deductions: Annual deductions authorised by a CRA letter of
            authority (TD1 "Reduction in tax deductions" / Form T1213 — T4127 factor
            ``F1``), ``Decimal`` ≥ 0. Requires the CRA letter; not operator-set at
            will.
        on_dependants_count: (Ontario only) Number of dependent children under 19 for
            the Ontario tax reduction (T4127 factor ``Y``), ``int`` ≥ 0.
        on_disabled_dependants_count: (Ontario only) Number of dependants with a mental
            or physical infirmity for the Ontario tax reduction (``Y``), ``int`` ≥ 0.
        no_income_tax: TD1 "Total income is less than the total claim amount" — when
            ``True`` the employer deducts no federal/provincial income tax; CPP and EI
            still apply.
        multiple_employers: TD1 "More than one employer or payer at the same time" —
            a data-entry aid; when ``True`` the employee should claim code ``0`` on
            both TD1s. No engine effect (the claim codes carry the rule).
        hire_date: First day of employment, if recorded.
        termination_date: Last day of employment, if terminated.
        status: ``"active"`` or ``"terminated"``.
        payment_method: ``"eft"`` or ``"cheque"``.
        bank_institution: EFT institution number (3 digits) — sensitive; never logged.
        bank_transit: EFT transit/branch number (5 digits) — sensitive; never logged.
        bank_account: EFT account number (≤12 digits) — sensitive; never logged.
    """

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    id: int | None = None
    employee_number: str = Field(min_length=1)
    first_name: str = Field(min_length=1)
    middle_name: str | None = None
    last_name: str = Field(min_length=1)

    # Sensitive PII — never logged.
    sin: str
    date_of_birth: date

    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province: str | None = None
    postal_code: str | None = None
    country: str = "CA"
    email: str | None = None
    phone: str | None = None
    department: str | None = None

    province_of_employment: str
    pay_period: int
    pay_rate: Decimal
    pay_type: str
    td1_federal_claim_code: int = Field(ge=0, le=10)
    td1_provincial_claim_code: int = Field(ge=0, le=10)
    additional_tax: Decimal = Decimal("0")
    rpp_default: Decimal = Decimal("0")
    group_rrsp_default: Decimal = Decimal("0")
    charitable_donations_default: Decimal = Decimal("0")
    union_dues_default: Decimal = Decimal("0")

    # CPP/QPP and EI exemption reasons — drive both the per-period
    # calculation and the T4 box 28 indicator. Default ``none`` (contributes).
    cpp_exempt_reason: str = "none"
    ei_exempt_reason: str = "none"
    # CPT30 election effective date (first of the month after Part C is signed);
    # only meaningful when ``cpp_exempt_reason == "cpt30_election"``.
    cpt30_effective_date: date | None = None

    # TD1 additional engine inputs. All default to the no-effect value.
    prescribed_zone_deduction: Decimal = Decimal("0")  # HD (northern deduction)
    authorized_annual_deductions: Decimal = Decimal("0")  # F1 (letter of authority)
    on_dependants_count: int = Field(default=0, ge=0)  # Y — ON children under 19
    on_disabled_dependants_count: int = Field(default=0, ge=0)  # Y — ON infirm dependants
    no_income_tax: bool = False  # TD1 "total income < total claim"
    multiple_employers: bool = False  # TD1 "more than one employer" (data-entry aid)

    hire_date: date | None = None
    termination_date: date | None = None
    status: str = "active"
    payment_method: str = "cheque"

    # T4 box 45 — employer-offered dental benefits code (1-5), or ``None`` until
    # recorded. Mandatory on the T4 for 2023+ (see :data:`DENTAL_BENEFIT_CODES`).
    dental_benefit_code: int | None = None

    # T4 box 29 — employment code (11-17) for a special-worker category, or
    # ``None`` for standard employment (box 29 blank). See :data:`EMPLOYMENT_CODES`.
    employment_code: int | None = None

    # Sensitive EFT banking details — never logged.
    bank_institution: str | None = None
    bank_transit: str | None = None
    bank_account: str | None = None

    @field_validator(
        "pay_rate",
        "additional_tax",
        "rpp_default",
        "group_rrsp_default",
        "charitable_donations_default",
        "union_dues_default",
        "prescribed_zone_deduction",
        "authorized_annual_deductions",
        mode="before",
    )
    @classmethod
    def _finite_money(cls, value: object) -> Decimal:
        """Coerce each money field to a finite ``Decimal`` (never float)."""
        return finite_money(value)

    @field_validator("sin")
    @classmethod
    def _validate_sin(cls, value: str) -> str:
        """Validate and canonicalise the SIN; errors never echo the value."""
        return normalize_sin(value)

    @field_validator("province_of_employment")
    @classmethod
    def _province_supported(cls, value: str) -> str:
        """Reject a province of employment the engine does not support."""
        code = value.strip().upper()
        if code not in SUPPORTED_PROVINCES:
            raise ValueError(
                f"Unsupported province {value!r}; supported: {', '.join(SUPPORTED_PROVINCES)}"
            )
        return code

    @field_validator("pay_period")
    @classmethod
    def _pay_period_supported(cls, value: int) -> int:
        """Reject a pay-period frequency outside the four CRA standard ones."""
        if value not in SUPPORTED_PAY_PERIODS:
            raise ValueError(
                f"Unsupported pay period {value!r}; supported: "
                f"{', '.join(str(p) for p in SUPPORTED_PAY_PERIODS)}"
            )
        return value

    @field_validator("pay_type")
    @classmethod
    def _pay_type_valid(cls, value: str) -> str:
        """Reject a pay type outside ``salary``/``hourly``."""
        if value not in PAY_TYPES:
            raise ValueError(f"pay_type must be one of {', '.join(PAY_TYPES)}")
        return value

    @field_validator("status")
    @classmethod
    def _status_valid(cls, value: str) -> str:
        """Reject a status outside ``active``/``terminated``."""
        if value not in EMPLOYEE_STATUSES:
            raise ValueError(f"status must be one of {', '.join(EMPLOYEE_STATUSES)}")
        return value

    @field_validator("payment_method")
    @classmethod
    def _payment_method_valid(cls, value: str) -> str:
        """Reject a payment method outside ``eft``/``cheque``."""
        if value not in PAYMENT_METHODS:
            raise ValueError(f"payment_method must be one of {', '.join(PAYMENT_METHODS)}")
        return value

    @field_validator("dental_benefit_code")
    @classmethod
    def _dental_code_valid(cls, value: int | None) -> int | None:
        """Reject a dental-benefit code outside 1-5 (``None`` = not yet recorded)."""
        if value is not None and value not in DENTAL_BENEFIT_CODES:
            raise ValueError(
                f"dental_benefit_code must be one of {', '.join(map(str, DENTAL_BENEFIT_CODES))}"
            )
        return value

    @field_validator("employment_code")
    @classmethod
    def _employment_code_valid(cls, value: int | None) -> int | None:
        """Reject a box-29 employment code outside 11-17 (``None`` = standard)."""
        if value is not None and value not in EMPLOYMENT_CODES:
            raise ValueError(
                f"employment_code must be one of {', '.join(map(str, EMPLOYMENT_CODES))}"
            )
        return value

    @field_validator(
        "pay_rate",
        "additional_tax",
        "rpp_default",
        "group_rrsp_default",
        "charitable_donations_default",
        "union_dues_default",
        "prescribed_zone_deduction",
        "authorized_annual_deductions",
    )
    @classmethod
    def _money_non_negative(cls, value: Decimal) -> Decimal:
        """Ensure a monetary field is a finite, non-negative ``Decimal``."""
        parsed = parse_money(value)
        if parsed < 0:
            raise ValueError("Amount must not be negative")
        return parsed

    @field_validator("cpp_exempt_reason")
    @classmethod
    def _cpp_reason_valid(cls, value: str) -> str:
        """Reject a CPP exemption reason outside :data:`CPP_EXEMPT_REASONS`."""
        if value not in CPP_EXEMPT_REASONS:
            raise ValueError(f"cpp_exempt_reason must be one of {', '.join(CPP_EXEMPT_REASONS)}")
        return value

    @field_validator("ei_exempt_reason")
    @classmethod
    def _ei_reason_valid(cls, value: str) -> str:
        """Reject an EI exemption reason outside :data:`EI_EXEMPT_REASONS`."""
        if value not in EI_EXEMPT_REASONS:
            raise ValueError(f"ei_exempt_reason must be one of {', '.join(EI_EXEMPT_REASONS)}")
        return value

    @model_validator(mode="after")
    def _cpt30_date_only_for_election(self) -> Employee:
        """A CPT30 effective date is meaningful only for a CPT30 election.

        Guards against a stray date on an employee whose CPP reason is not a CPT30
        election (which would silently prorate nothing / mislead the reader).
        """
        if self.cpt30_effective_date is not None and self.cpp_exempt_reason != "cpt30_election":
            raise ValueError(
                "cpt30_effective_date may only be set when cpp_exempt_reason is 'cpt30_election'"
            )
        return self

    @model_validator(mode="after")
    def _group_rrsp_within_rpp(self) -> Employee:
        """The group-RRSP portion cannot exceed the registered contribution (F).

        Box 20 is ``rpp_default - group_rrsp_default``; a group-RRSP default larger
        than the RPP/RRSP default would make box 20 negative (RC4120 box 20).
        """
        if self.group_rrsp_default > self.rpp_default:
            raise ValueError(
                "group_rrsp_default must not exceed rpp_default "
                "(the group-RRSP portion is part of the registered contribution)"
            )
        return self

    @property
    def full_name(self) -> str:
        """The employee's full name, middle name included when present."""
        parts = [self.first_name, self.middle_name, self.last_name]
        return " ".join(part for part in parts if part)

    @property
    def has_cpp_exemption(self) -> bool:
        """Whether the employee has a CPP/QPP exemption beyond the age rule.

        ``True`` for a CPT30 election or a statutory excluded-employment/other
        exemption; ``False`` for ``none`` and for ``age`` (the 18/70 rule is applied
        via the ``PM`` month proration, not an exemption). Used by the pay-run wiring
        to decide whether to reduce the pensionable base.
        """
        return self.cpp_exempt_reason not in ("none", "age")

    @property
    def has_ei_exemption(self) -> bool:
        """Whether the employee has an EI exemption (any non-``none`` reason)."""
        return self.ei_exempt_reason != "none"

    def cpp_exempt_full_year(self, tax_year: int) -> bool:
        """Whether the employee is CPP/QPP exempt for the WHOLE of ``tax_year``.

        This is the T4 box 28 CPP/QPP indicator (RC4120): checked only when the
        employee was non-contributory for the entire reporting period. A statutory
        excluded-employment/other exemption is full-year. A CPT30 election is
        full-year only when it was already in effect before the year began
        (``cpt30_effective_date`` in an earlier year); a mid-year election leaves
        box 28 blank and reports the real prorated box 16/26 instead.

        Args:
            tax_year: The calendar tax year the T4 covers.

        Returns:
            ``True`` if box 28 CPP/QPP should be reported for this employee-year.
        """
        reason = self.cpp_exempt_reason
        if reason in ("none", "age"):
            return False
        if reason == "cpt30_election":
            eff = self.cpt30_effective_date
            # In effect the whole year only if it took effect before this year began.
            return eff is not None and eff <= date(tax_year, 1, 1)
        # excluded_employment / other — a full-year statutory exemption.
        return True

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Employee:
        """Build an :class:`Employee` from an ``employee`` result row.

        TEXT money columns coerce to ``Decimal`` and ISO date columns to
        :class:`~datetime.date` via Pydantic. The SIN is re-validated on the way
        out as well, which is harmless for already-canonical stored values.

        Args:
            row: A :class:`sqlite3.Row` selecting the ``employee`` columns by
                name (see
                :data:`payette.services.employee_service.EMPLOYEE_COLUMNS`).

        Returns:
            The corresponding :class:`Employee`.
        """
        return cls(**dict(row))
