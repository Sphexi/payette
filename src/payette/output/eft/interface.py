# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Pluggable payment-file interface and shared EFT value objects.

Payette can write a direct-deposit **EFT file** for employees paid by EFT. The
Canadian baseline is **Payments Canada Standard 005** (the "CPA-005" 1464-byte
fixed-width AFT credit file); every major bank accepts a Standard-005 file but
applies its *own field edits* (data-centre code, return-path account, record
counting, line terminator, ...). The official standard is also known to contain
omissions. The format is therefore **pluggable**, and the output must be
**validated against the target bank's actual specification** — this package
ships a structurally valid generic generator; per-bank profiles and their
byte-for-byte validation are layered on top.

This module holds the pieces every generator shares:

* the frozen input value objects (:class:`EftEntry`, :class:`EftFileData`) that
  :mod:`payette.services.output_service` assembles from the database,
* the :class:`BankProfile` that carries a bank's field edits,
* the :class:`PaymentFileGenerator` protocol every generator implements, and
* a small registry (:func:`register_generator` / :func:`get_generator`) so a
  bank-specific variant — or TD's older 80-byte layout — can be added later
  without touching the callers.

Generators are **pure**: they take a validated
:class:`EftFileData` plus an output path, write the file, and return the path.
They read no database and drive no Qt. Banking details are sensitive PII:
they appear only inside the EFT file, never in a log or an error
message.

Future direction: keep CPA-005 as the built-in default but
make *other* formats — especially third-party payment-company formats — data-
driven, described by a spec/mapping file that a generic (fixed-width **and** CSV)
engine reads, so a new format is a dropped-in spec with no serialisation code.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, field_validator

from payette.models.validators import finite_money


class EftEntry(BaseModel):
    """One direct-deposit credit within an EFT file.

    Frozen. Carries the payee's banking coordinates and the net amount to
    deposit. The banking fields are validated for shape here so a malformed file
    fails early rather than at the bank; **validation errors never echo the
    account number**.

    Attributes:
        payee_name: The employee's full name (the deposit's recipient name).
        amount: The amount to deposit (the employee's net pay for the run), > 0.
        institution: The payee bank's 3-digit institution number.
        transit: The payee branch's 5-digit transit number.
        account: The payee's account number (1-12 characters).
        reference: A per-payment cross-reference (e.g. the employee number).
    """

    model_config = ConfigDict(frozen=True)

    payee_name: str
    amount: Decimal
    institution: str
    transit: str
    account: str
    reference: str = ""

    @field_validator("amount", mode="before")
    @classmethod
    def _finite_amount(cls, value: object) -> Decimal:
        """Coerce the amount to a finite ``Decimal`` (never float)."""
        return finite_money(value)

    @field_validator("amount")
    @classmethod
    def _amount_positive(cls, value: Decimal) -> Decimal:
        """Reject a zero or negative deposit — there is nothing to pay."""
        if value <= 0:
            raise ValueError("EFT deposit amount must be positive")
        return value

    @field_validator("institution")
    @classmethod
    def _institution_shape(cls, value: str) -> str:
        """Require a 3-digit institution number (error never echoes banking data)."""
        digits = value.strip()
        if len(digits) != 3 or not digits.isdigit():
            raise ValueError("Bank institution number must be exactly 3 digits")
        return digits

    @field_validator("transit")
    @classmethod
    def _transit_shape(cls, value: str) -> str:
        """Require a 5-digit transit number (error never echoes banking data)."""
        digits = value.strip()
        if len(digits) != 5 or not digits.isdigit():
            raise ValueError("Bank transit number must be exactly 5 digits")
        return digits

    @field_validator("account")
    @classmethod
    def _account_shape(cls, value: str) -> str:
        """Require a 1-12 character account number (error never echoes it)."""
        account = value.strip()
        if not 1 <= len(account) <= 12:
            raise ValueError("Bank account number must be 1 to 12 characters")
        return account


class EftFileData(BaseModel):
    """The assembled inputs for one EFT credit file.

    Frozen. Combines the employer's originator identity and settlement account
    with the per-employee credits. The control total is derived (:attr:`total`)
    so it always reconciles with the entries.

    Attributes:
        originator_id: The bank-assigned originator / origination-control ID.
        originator_short_name: The originator's short name (<=15 chars on file).
        originator_long_name: The originator's long name (<=30 chars on file).
        file_creation_number: The rotating file-creation number (0001-9999).
        creation_date: The date the file is created (goes in the header).
        due_date: The date funds are to be available (the run's pay date).
        settlement_institution: The originator settlement account's institution.
        settlement_transit: The originator settlement account's transit.
        settlement_account: The originator settlement account number.
        entries: The per-employee credits, in payment order.
    """

    model_config = ConfigDict(frozen=True)

    originator_id: str
    originator_short_name: str
    originator_long_name: str
    file_creation_number: int
    creation_date: date
    due_date: date
    settlement_institution: str
    settlement_transit: str
    settlement_account: str
    entries: list[EftEntry]

    @property
    def total(self) -> Decimal:
        """The sum of all deposit amounts in the file (Decimal)."""
        total = Decimal("0")
        for entry in self.entries:
            total += entry.amount
        return total


class BankProfile(BaseModel):
    """A bank's Standard-005 field edits — the format is pluggable.

    Frozen. Every Canadian bank accepts a Standard-005 file but supplies its own
    edits on the header, the return path, and the transaction code. A profile
    captures exactly those differences; the generic default follows the vendor-
    neutral Payments Canada Standard 005 and derives the return path from the
    originator's own settlement account. Concrete per-bank profiles (RBC, TD,
    CIBC, ...) are added from each bank's published specification and validated
    byte-for-byte against it.

    Attributes:
        key: The format registry key (e.g. ``"cpa005"``).
        display_name: A human-readable name for the generator/profile.
        transaction_type: The 3-digit CPA transaction-type code (``200`` = payroll
            deposit).
        destination_data_centre: The 5-digit destination data-centre code the bank
            assigns; blank (zero-filled) in the generic profile.
        return_institution: Institution for the return/charge-back path, or ``None``
            to reuse the originator's settlement institution.
        return_transit: Transit for the return path, or ``None`` to reuse settlement.
        return_account: Account for the return path, or ``None`` to reuse settlement.
        line_terminator: Bytes that separate 1464-char records (CR/LF by default).
    """

    model_config = ConfigDict(frozen=True)

    key: str = "cpa005"
    display_name: str = "CPA-005 (generic Standard 005, 1464-byte)"
    transaction_type: str = "200"
    destination_data_centre: str = ""
    return_institution: str | None = None
    return_transit: str | None = None
    return_account: str | None = None
    line_terminator: str = "\r\n"


# The vendor-neutral default: Payments Canada Standard 005 with no bank-specific
# edits. Concrete bank profiles override only the fields that bank changes.
GENERIC_PROFILE = BankProfile()


@runtime_checkable
class PaymentFileGenerator(Protocol):
    """The contract every payment-file generator implements.

    A generator turns an :class:`EftFileData` into a file on disk. Keeping this a
    protocol lets the CPA-005 generator, a bank-specific variant, or TD's 80-byte
    layout all be dispatched the same way by the output service and the UI.

    Attributes:
        format_key: The registry key used to select this generator.
        display_name: A human-readable name for menus and messages.
        file_extension: The suffix for the save dialog's default file name.
    """

    format_key: str
    display_name: str
    file_extension: str

    def generate(self, data: EftFileData, out_path: Path | str) -> Path:
        """Write ``data`` to ``out_path`` and return the written path."""
        ...


# The format registry. Populated in :mod:`payette.output.eft` (the package
# ``__init__``) to avoid an import cycle between this module and the generators.
_GENERATORS: dict[str, PaymentFileGenerator] = {}


def register_generator(generator: PaymentFileGenerator) -> None:
    """Register a payment-file generator under its ``format_key``.

    Args:
        generator: The generator to register. A later registration for the same
            key replaces the earlier one (so a bank profile can override a
            default in place).
    """
    _GENERATORS[generator.format_key] = generator


def get_generator(format_key: str) -> PaymentFileGenerator:
    """Return the registered generator for ``format_key``.

    Args:
        format_key: The format to look up (e.g. ``app_settings.default_bank_format``).

    Returns:
        The matching :class:`PaymentFileGenerator`.

    Raises:
        KeyError: If no generator is registered for ``format_key``.
    """
    try:
        return _GENERATORS[format_key]
    except KeyError:
        raise KeyError(
            f"No EFT payment-file generator registered for format {format_key!r}"
        ) from None


def available_formats() -> dict[str, str]:
    """Return a mapping of registered ``format_key`` → ``display_name``."""
    return {key: gen.display_name for key, gen in _GENERATORS.items()}
