# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""T4A slip and T4A Summary domain models (RC4157 / t4a.xsd).

Typed representations of a year-end **T4A slip** (one per recipient per tax year,
mirroring the ``t4a_slip`` table) and the computed **T4A Summary** (the totals
across a tax year's T4A slips).

Unlike a T4, a **T4A recipient is not a payroll employee** — it is a pensioner or
a self-employed payee (fees for services / self-employed commissions). Each slip
is therefore **operator-entered**, carrying the recipient's identity inline and
transcribed as filed (no engine, no recompute). The box list and rules
are confirmed against CRA **RC4157** (*Deducting Income Tax on Pension and Other
Income and Filing the T4A Slip and Summary*) and the vendored ``t4a.xsd`` — no
invented boxes. The six numbered amount boxes Payette reports map
one-for-one to ``T4aAmtType`` in ``t4a.xsd``:

* **016** Pension or superannuation — ``pens_spran_amt``.
* **018** Lump-sum payments — ``lsp_amt``.
* **020** Self-employed commissions — ``self_empl_cmsn_amt``.
* **022** Income tax deducted — ``itx_ddct_amt``.
* **024** Annuities — ``annty_amt``.
* **048** Fees for services — ``fee_or_oth_srvc_amt``.

The T4A's ``OTH_INFO`` / ``ADD_INFO`` groups (the ~65 Other-Information codes and
the spousal-plan indicators) are a **separately-scoped follow-up** — this first cut
ships the six numbered boxes, which cover the common small-employer triggers.

All monetary fields are :class:`~decimal.Decimal`; stored as canonical
decimal TEXT in SQLite. The models are frozen. SIN and BN are sensitive PII and
never logged.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

# Recipient identifier shapes (t4a.xsd simple types): a SIN is 1-9 digits
# (``sinType``), a recipient BN is the 15-char ``\d{9}\p{L}{2}\d{4}`` (``bnType``).
_SIN_RE = re.compile(r"^\d{1,9}$")
_BN_RE = re.compile(r"^\d{9}[A-Za-z]{2}\d{4}$")

# The T4A recipient kinds Payette supports. An *individual* reports a surname +
# SIN; a *business* reports a corporate name + BN.
RECIPIENT_INDIVIDUAL = "individual"
RECIPIENT_BUSINESS = "business"


class T4ASlip(BaseModel):
    """One recipient's operator-entered T4A slip for one tax year.

    Mirrors the ``t4a_slip`` table. The recipient identity is stored inline (a T4A
    recipient is not an ``employee`` row). The model is frozen; ``id`` is ``None``
    before the row is inserted. Exactly one of ``recipient_sin`` /
    ``recipient_bn`` is set, matching ``recipient_type``; the serializer fills the
    schema-mandatory counterpart with the CRA all-zeros placeholder.

    Attributes:
        id: Database primary key, or ``None`` before insertion.
        tax_year: The calendar tax year the slip covers.
        recipient_type: ``"individual"`` or ``"business"``.
        recipient_last_name: Individual recipient surname (``RCPNT_NM/snm``);
            required for an individual, ``None`` for a business.
        recipient_first_name: Individual given name (``gvn_nm``), optional.
        recipient_initial: Individual second-name initial (``init``), optional.
        recipient_business_name: Business/corporate name (``RCPNT_CORP_NM/l1_nm``);
            required for a business, ``None`` for an individual.
        recipient_sin: Individual recipient SIN (``sin``), or ``None``.
        recipient_bn: Business recipient 15-char BN (``rcpnt_bn``), or ``None``.
        recipient_account_number: Recipient's own reference number (``rcpnt_nbr``,
            ≤20 chars), or ``None``.
        address_line1/2, city, province, postal_code, country: Recipient mailing
            address (``RCPNT_ADDR``); any may be ``None``.
        box_016_pension: Box 016 — pension or superannuation.
        box_018_lump_sum: Box 018 — lump-sum payments.
        box_020_self_employed_commissions: Box 020 — self-employed commissions.
        box_022_income_tax: Box 022 — income tax deducted.
        box_024_annuities: Box 024 — annuities.
        box_048_fees_for_services: Box 048 — fees for services.
        report_type_code: ``"O"`` original, ``"A"`` amended, ``"C"`` cancelled.
        amendment_note: Optional per-slip reason for an amended/cancelled slip.
    """

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    tax_year: int
    recipient_type: str

    recipient_last_name: str | None = None
    recipient_first_name: str | None = None
    recipient_initial: str | None = None
    recipient_business_name: str | None = None

    recipient_sin: str | None = None
    recipient_bn: str | None = None
    recipient_account_number: str | None = None

    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province: str | None = None
    postal_code: str | None = None
    country: str | None = None

    box_016_pension: Decimal = Decimal("0")
    box_018_lump_sum: Decimal = Decimal("0")
    box_020_self_employed_commissions: Decimal = Decimal("0")
    box_022_income_tax: Decimal = Decimal("0")
    box_024_annuities: Decimal = Decimal("0")
    box_048_fees_for_services: Decimal = Decimal("0")

    report_type_code: str = "O"
    amendment_note: str | None = None

    @field_validator("recipient_type")
    @classmethod
    def _recipient_type_valid(cls, value: str) -> str:
        if value not in (RECIPIENT_INDIVIDUAL, RECIPIENT_BUSINESS):
            raise ValueError("recipient type must be 'individual' or 'business'")
        return value

    @field_validator("recipient_sin")
    @classmethod
    def _sin_valid(cls, value: str | None) -> str | None:
        # Message is value-free: reports only the shape, never the SIN.
        if value is not None and not _SIN_RE.match(value):
            raise ValueError("recipient SIN must be 1-9 numeric digits")
        return value

    @field_validator("recipient_bn")
    @classmethod
    def _bn_valid(cls, value: str | None) -> str | None:
        if value is not None and not _BN_RE.match(value):
            raise ValueError(
                "recipient business number must be a 15-character BN (000000000AA0000)"
            )
        return value

    @field_validator("report_type_code")
    @classmethod
    def _report_type_valid(cls, value: str) -> str:
        # slipDataType (t4a.xsd) permits O/A/C for a T4A amendment.
        if value not in ("O", "A", "C"):
            raise ValueError("report type code must be 'O', 'A', or 'C'")
        return value

    @model_validator(mode="after")
    def _identity_consistent(self) -> T4ASlip:
        """Enforce the individual/business identity rules (RC4157, refuse-to-file).

        An **individual** needs a surname and a SIN and carries no BN/corporate
        name; a **business** needs a corporate name and a BN and carries no
        SIN/personal name. This is a T4A-mandatory-field guard: a slip
        that cannot identify its recipient is refused at construction, never
        emitted.
        """
        if self.recipient_type == RECIPIENT_INDIVIDUAL:
            if not (self.recipient_last_name or "").strip():
                raise ValueError("an individual T4A recipient needs a surname (RCPNT_NM)")
            if not self.recipient_sin:
                raise ValueError("an individual T4A recipient needs a SIN")
            if self.recipient_bn or self.recipient_business_name:
                raise ValueError(
                    "an individual T4A recipient must not carry a business number or corporate name"
                )
        else:  # RECIPIENT_BUSINESS
            if not (self.recipient_business_name or "").strip():
                raise ValueError("a business T4A recipient needs a corporate name (RCPNT_CORP_NM)")
            if not self.recipient_bn:
                raise ValueError("a business T4A recipient needs a business number")
            if self.recipient_sin or self.recipient_last_name:
                raise ValueError("a business T4A recipient must not carry a SIN or personal name")
        return self

    @property
    def recipient_display_name(self) -> str:
        """A human-facing recipient name for the slip list / PDF (never a SIN)."""
        if self.recipient_type == RECIPIENT_BUSINESS:
            return (self.recipient_business_name or "").strip() or "(business)"
        parts = [self.recipient_last_name or "", self.recipient_first_name or ""]
        joined = ", ".join(part.strip() for part in parts if part.strip())
        return joined or "(recipient)"

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> T4ASlip:
        """Build a :class:`T4ASlip` from a ``t4a_slip`` result row."""
        return cls(**dict(row))


# The T4A slip money columns written to / read from ``t4a_slip``, in a fixed
# order matching the :class:`T4ASlip` box fields one-for-one.
T4A_SLIP_BOX_FIELDS: tuple[str, ...] = (
    "box_016_pension",
    "box_018_lump_sum",
    "box_020_self_employed_commissions",
    "box_022_income_tax",
    "box_024_annuities",
    "box_048_fees_for_services",
)


class T4ASummary(BaseModel):
    """The T4A Summary for one tax year — totals across all T4A slips.

    Sums each numbered box across the year's T4A slips (in :class:`~decimal.Decimal`,
    never SQL ``SUM`` on TEXT money). Frozen. The total elements map to
    ``T4aTotalsType`` in ``t4a.xsd``.

    Attributes:
        tax_year: The calendar tax year.
        slip_count: Number of T4A slips in the summary.
        total_pension: Σ box 016 — ``tot_pens_spran_amt``.
        total_lump_sum: Σ box 018 — ``tot_lsp_amt``.
        total_self_employed_commissions: Σ box 020 — ``tot_self_cmsn_amt``.
        total_annuities: Σ box 024 — ``tot_annty_incamt``.
        total_income_tax: Σ box 022 — ``tot_itx_dedn_amt``.
        total_fees_for_services: Σ box 048 — ``rpt_tot_fee_srvc_amt``.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    slip_count: int = 0

    total_pension: Decimal = Decimal("0")
    total_lump_sum: Decimal = Decimal("0")
    total_self_employed_commissions: Decimal = Decimal("0")
    total_annuities: Decimal = Decimal("0")
    total_income_tax: Decimal = Decimal("0")
    total_fees_for_services: Decimal = Decimal("0")

    @classmethod
    def from_slips(cls, tax_year: int, slips: Iterable[T4ASlip]) -> T4ASummary:
        """Total a tax year's T4A slips into a :class:`T4ASummary`."""
        count = 0
        totals = {field: Decimal("0") for field in T4A_SLIP_BOX_FIELDS}
        for slip in slips:
            count += 1
            for field in T4A_SLIP_BOX_FIELDS:
                totals[field] += getattr(slip, field)
        return cls(
            tax_year=tax_year,
            slip_count=count,
            total_pension=totals["box_016_pension"],
            total_lump_sum=totals["box_018_lump_sum"],
            total_self_employed_commissions=totals["box_020_self_employed_commissions"],
            total_annuities=totals["box_024_annuities"],
            total_income_tax=totals["box_022_income_tax"],
            total_fees_for_services=totals["box_048_fees_for_services"],
        )
