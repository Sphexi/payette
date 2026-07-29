# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The single employer profile domain model.

Payette is single-tenant: exactly one employer entity, stored as the single row
(``id = 1``) of the ``employer`` table. This module defines the Pydantic v2
:class:`Employer` model mirroring that table — legal/operating identity, the CRA
business number and RP payroll-program account, physical and mailing addresses,
contact fields, remitter type, a convenience default province, and the EFT
originator fields used only when a CPA-005 payment file is produced.

The model is frozen (a validated profile is treated as immutable; edits build a
new instance) and carries only presentation/validation concerns. Persistence
lives in :mod:`payette.services.employer_service`; :meth:`Employer.from_row`
rebuilds an instance from a database row.
"""

from __future__ import annotations

import re
import sqlite3

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from payette.engine.interface import SUPPORTED_PROVINCES
from payette.models.validators import normalize_sin

# The fixed primary key of the single employer row (CHECK (id = 1) in the schema).
EMPLOYER_ID = 1

# Employer kinds. ``incorporated`` (or an unset kind) reports no
# proprietor SIN; the two unincorporated kinds must report the proprietor(s)' SIN
# on the T4 Summary (PPRTR_SIN, RC4120).
EMPLOYER_KINDS: frozenset[str] = frozenset({"incorporated", "sole_proprietor", "partnership"})
UNINCORPORATED_KINDS: frozenset[str] = frozenset({"sole_proprietor", "partnership"})


class Employer(BaseModel):
    """The single employer entity's full profile (one ``employer`` row).

    Mirrors the ``employer`` table. Only :attr:`legal_name` is required; every
    other identity/address/contact/EFT field is optional and may be filled in
    over time. :attr:`default_province`, when set, is constrained to the supported
    jurisdictions in :data:`~payette.engine.interface.SUPPORTED_PROVINCES` (the
    twelve non-Quebec provinces/territories plus Quebec);
    address-province fields are free text because an address may be foreign.

    Attributes:
        id: The fixed primary key of the single employer row (always ``1``).
        legal_name: The employer's legal name (required).
        operating_name: Operating/trade name, if different from the legal name.
        business_number: CRA Business Number (BN).
        rp_account: CRA payroll program (RP) account number.
        address_line1: Physical address line 1.
        address_line2: Physical address line 2.
        city: Physical address city.
        province: Physical address province/territory (free text; may be foreign).
        postal_code: Physical address postal/ZIP code.
        country: Physical address country (defaults to ``"CA"``).
        mailing_address_line1: Mailing address line 1.
        mailing_address_line2: Mailing address line 2.
        mailing_city: Mailing address city.
        mailing_province: Mailing address province/territory (free text).
        mailing_postal_code: Mailing address postal/ZIP code.
        mailing_country: Mailing address country (defaults to ``"CA"``).
        contact_name: Primary contact person's name.
        contact_email: Primary contact email address.
        contact_phone: Primary contact phone number.
        remitter_type: CRA source-deduction remitter type/frequency label.
        rq_remitter_type: Revenu Québec source-deduction remitter frequency label,
            independent of :attr:`remitter_type`. Operator-set;
            resolved to an RQ frequency by
            :func:`payette.services.resolve_rq_frequency`. ``None`` until set.
        rpp_dpsp_registration_number: 7-digit RPP/DPSP registration number the CRA
            issues (T4 box 50), or ``None``. Reported on a slip that has RPP
            contributions (box 20) or a pension adjustment (box 52); single-plan
            employer assumption (RC4120).
        default_province: Convenience default province for new employees; one of
            :data:`~payette.engine.interface.SUPPORTED_PROVINCES` or ``None``.
        eft_originator_id: CPA-005 originator/data-centre ID (EFT files only).
        eft_settlement_institution: Settlement account institution number.
        eft_settlement_transit: Settlement account transit/branch number.
        eft_settlement_account: Settlement account number (EFT files only).
        eft_originator_short_name: Originator short name for CPA-005 records.
        eft_originator_long_name: Originator long name for CPA-005 records.
        eft_file_creation_number: Rotating CPA-005 file-creation number (1-9999).
        employer_kind: Whether the employer is ``"incorporated"``,
            ``"sole_proprietor"``, or ``"partnership"``, or ``None`` if
            unspecified. The two unincorporated kinds must report the
            proprietor(s)' SIN on the T4 Summary (RC4120); an incorporated or
            unspecified employer reports none.
        proprietor1_sin: The (first) proprietor's SIN, reported on the T4 Summary
            (``PPRTR_SIN`` → ``pprtr_1_sin``) for an unincorporated employer, or
            ``None``. Sensitive PII: never logged; belongs only on the
            Summary. Required to file when :attr:`employer_kind` is unincorporated
            (enforced by the T4 XML filing guard, not the model).
        proprietor2_sin: The second proprietor's SIN of a partnership
            (``pprtr_2_sin``), or ``None``. Sensitive PII. Only valid
            alongside :attr:`proprietor1_sin`.
    """

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    id: int = EMPLOYER_ID
    legal_name: str = Field(min_length=1)
    operating_name: str | None = None
    business_number: str | None = None
    rp_account: str | None = None

    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province: str | None = None
    postal_code: str | None = None
    country: str = "CA"

    mailing_address_line1: str | None = None
    mailing_address_line2: str | None = None
    mailing_city: str | None = None
    mailing_province: str | None = None
    mailing_postal_code: str | None = None
    mailing_country: str = "CA"

    contact_name: str | None = None
    contact_email: str | None = None
    contact_phone: str | None = None

    remitter_type: str | None = None
    rq_remitter_type: str | None = None
    rpp_dpsp_registration_number: str | None = None
    default_province: str | None = None

    eft_originator_id: str | None = None
    eft_settlement_institution: str | None = None
    eft_settlement_transit: str | None = None
    eft_settlement_account: str | None = None
    eft_originator_short_name: str | None = None
    eft_originator_long_name: str | None = None
    eft_file_creation_number: int = Field(default=1, ge=1, le=9999)

    # Employer kind + proprietor SIN(s) for the T4 Summary.
    employer_kind: str | None = None
    proprietor1_sin: str | None = None
    proprietor2_sin: str | None = None

    @property
    def is_unincorporated(self) -> bool:
        """Whether this is a sole proprietorship or partnership (needs PPRTR_SIN)."""
        return self.employer_kind in UNINCORPORATED_KINDS

    @field_validator("employer_kind")
    @classmethod
    def _employer_kind_known(cls, value: str | None) -> str | None:
        """Constrain the employer kind to the known set (or ``None``)."""
        if value is None or value == "":
            return None
        kind = value.strip().lower()
        if kind not in EMPLOYER_KINDS:
            raise ValueError(
                f"Unknown employer kind {value!r}; expected one of "
                f"{', '.join(sorted(EMPLOYER_KINDS))}"
            )
        return kind

    @field_validator("proprietor1_sin", "proprietor2_sin")
    @classmethod
    def _proprietor_sin_valid(cls, value: str | None) -> str | None:
        """Validate a proprietor SIN to its canonical nine-digit form.

        Reuses :func:`~payette.models.validators.normalize_sin`, whose error
        message never echoes the SIN value, so a validation failure surfaces
        without leaking the number.
        """
        if value is None or value == "":
            return None
        return normalize_sin(value)

    @model_validator(mode="after")
    def _proprietor2_needs_proprietor1(self) -> Employer:
        """A second proprietor SIN is only valid alongside the first (RC4120)."""
        if self.proprietor2_sin is not None and self.proprietor1_sin is None:
            raise ValueError("A second proprietor SIN requires the first proprietor SIN to be set")
        return self

    @field_validator("default_province")
    @classmethod
    def _default_province_supported(cls, value: str | None) -> str | None:
        """Constrain a set default province to the in-scope jurisdictions."""
        if value is None or value == "":
            return None
        code = value.strip().upper()
        if code not in SUPPORTED_PROVINCES:
            raise ValueError(
                f"Unsupported province {value!r}; supported: {', '.join(SUPPORTED_PROVINCES)}"
            )
        return code

    @field_validator("rpp_dpsp_registration_number")
    @classmethod
    def _rpp_registration_valid(cls, value: str | None) -> str | None:
        """Constrain the RPP/DPSP registration number (box 50) to 7 digits."""
        if value is None or value == "":
            return None
        code = value.strip()
        if not re.fullmatch(r"\d{7}", code):
            raise ValueError("RPP/DPSP registration number (box 50) must be exactly 7 digits")
        return code

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Employer:
        """Build an :class:`Employer` from an ``employer`` result row.

        Args:
            row: A :class:`sqlite3.Row` selecting the ``employer`` columns by
                name (see :data:`payette.services.employer_service.EMPLOYER_COLUMNS`).

        Returns:
            The corresponding :class:`Employer`.
        """
        return cls(**dict(row))
