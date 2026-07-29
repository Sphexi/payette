# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared domain-model validation helpers.

Small, dependency-light validators reused across the Pydantic domain models in
this package. They centralise the field-normalisation rules that appear in more
than one model — Canadian SIN validation, money-string parsing to
:class:`~decimal.Decimal`, postal-code normalisation — so the rules live in one
place and every model applies them identically.

Design notes
------------
* **Money is ``Decimal``**. :func:`parse_money` accepts a
  ``Decimal``, ``int``, or human-typed string and returns a non-``NaN``/finite
  ``Decimal``; it never produces a ``float``.
* **SIN is sensitive PII**. :func:`normalize_sin` validates a Canadian
  Social Insurance Number by length and the Luhn check digit and returns the
  canonical nine-digit string. It raises a plain ``ValueError`` whose message
  **never contains the SIN value**, so a validation error can be surfaced or
  logged without leaking the number.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

# A Canadian SIN is nine digits validated by the Luhn algorithm. The province
# codes the domain accepts are the twelve non-Quebec jurisdictions defined once
# in the engine boundary; models import that single source of truth rather than
# redefining it (keeps the province set consistent app-wide).
_SIN_LENGTH = 9


def normalize_sin(value: str) -> str:
    """Validate a Canadian SIN and return its canonical nine-digit form.

    Accepts a SIN with or without separating spaces/hyphens (e.g. ``"046 454
    286"`` or ``"046-454-286"``), strips the separators, and validates that the
    result is nine digits passing the Luhn check-digit algorithm the CRA uses
    for SINs. The returned value is the bare nine-digit string.

    The SIN is sensitive PII: on failure this raises a
    ``ValueError`` whose message **never includes the SIN value**, so callers may
    surface or log the error without leaking the number.

    Args:
        value: The SIN as entered, possibly containing spaces or hyphens.

    Returns:
        The canonical nine-digit SIN string.

    Raises:
        ValueError: If the value is not nine digits or fails the Luhn check. The
            message contains no digits of the SIN.
    """
    digits = value.replace(" ", "").replace("-", "").strip()
    if len(digits) != _SIN_LENGTH or not digits.isdigit():
        raise ValueError("SIN must be 9 digits")
    if not _luhn_valid(digits):
        raise ValueError("SIN failed the check-digit validation")
    return digits


def _luhn_valid(digits: str) -> bool:
    """Return whether a nine-digit string passes the Luhn checksum.

    The Luhn algorithm (used by the CRA to validate SINs): from the rightmost
    digit, double every second digit; if a doubled value exceeds 9, subtract 9;
    the total of all resulting digits must be a multiple of 10.

    Args:
        digits: A nine-character string of decimal digits.

    Returns:
        ``True`` if the checksum is valid, otherwise ``False``.
    """
    total = 0
    # Double every second digit counting from the right (i.e. even 0-based
    # positions from the left for a nine-digit number).
    for index, char in enumerate(digits):
        digit = int(char)
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def parse_money(value: Decimal | int | str) -> Decimal:
    """Coerce a monetary value to a finite :class:`~decimal.Decimal`.

    Accepts a ``Decimal``, ``int``, or human-typed string (optionally containing
    surrounding whitespace, a leading ``$``, or thousands separators) and returns
    a finite, non-``NaN`` ``Decimal``. A ``float`` is intentionally **not**
    accepted: money never round-trips through binary floating point in Payette.

    Args:
        value: The amount as a ``Decimal``, ``int``, or string.

    Returns:
        The parsed, finite ``Decimal``.

    Raises:
        ValueError: If the string is not a valid decimal number, or the parsed
            value is not finite (``NaN``/infinity).
    """
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    else:
        cleaned = value.strip().lstrip("$").replace(",", "").replace(" ", "")
        if cleaned == "":
            raise ValueError("Amount must not be blank")
        try:
            parsed = Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError("Amount is not a valid number") from exc

    if not parsed.is_finite():
        raise ValueError("Amount must be a finite number")
    return parsed


def finite_money(value: object) -> Decimal:
    """Coerce a money-field value to a finite ``Decimal``, rejecting ``float``.

    A shared ``@field_validator(..., mode="before")`` helper for the domain models.
    It refuses a raw ``float`` outright — money never round-trips through binary
    floating point — and otherwise defers to :func:`parse_money`, so human-typed
    strings such as ``"$1,234.56"`` are cleaned before Pydantic's own stricter
    ``Decimal`` coercion would reject them. Running in ``before`` mode is what makes
    the float guard effective: a plain (``after``) validator would only see the
    value *after* Pydantic had already coerced the float to ``Decimal``.

    Args:
        value: The raw field value (``Decimal``, ``int``, or string).

    Returns:
        The parsed, finite ``Decimal``.

    Raises:
        ValueError: If ``value`` is a ``float`` or not a valid finite amount.
    """
    if isinstance(value, float):
        raise ValueError("money must be a string or Decimal, not float")
    if isinstance(value, Decimal | int | str):
        return parse_money(value)
    raise ValueError("money must be a string or Decimal")


def normalize_postal_code(value: str) -> str:
    """Normalise a Canadian postal code to ``A1A 1A1`` form.

    Uppercases the value and inserts a single space between the two halves of a
    six-character code. Values that are not six alphanumeric characters are
    returned uppercased and trimmed without further reformatting — postal-code
    correctness is not enforced here (addresses may be foreign or incomplete);
    this only tidies the common Canadian case.

    Args:
        value: The postal code as entered.

    Returns:
        The tidied postal code.
    """
    compact = value.strip().upper().replace(" ", "")
    if len(compact) == 6 and compact.isalnum():
        return f"{compact[:3]} {compact[3:]}"
    return value.strip().upper()
