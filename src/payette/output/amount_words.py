# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Convert a monetary :class:`~decimal.Decimal` to cheque words.

A cheque's legal (courtesy) line spells the amount in words, which protects the
numeric figure from tampering. This module renders a non-negative dollar amount
in the conventional Canadian cheque form::

    Decimal("1234.56")  ->  "One thousand two hundred thirty-four dollars and 56/100"
    Decimal("0.00")     ->  "Zero dollars and 00/100"
    Decimal("1.00")     ->  "One dollar and 00/100"

The cents are shown as a two-digit ``NN/100`` fraction (standard cheque
practice) rather than spelled out. Only the dollar count is written in words.

This is a money path: the input is quantised to cents with
:func:`~decimal.Decimal.quantize` (``ROUND_HALF_UP``, the CRA rounding rule) and
the integer dollar portion is decomposed exactly in the integer domain — no float
ever touches the value. Amounts must be non-negative (a cheque is never written
for a negative amount); the caller guards that a payee's net is positive before
producing a cheque.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

# Largest dollar amount this converter names. A payroll cheque never approaches a
# trillion dollars; refusing above it keeps the scale table small and makes an
# absurd input (a data-entry error) fail loudly rather than render nonsense.
_MAX_DOLLARS = 10**12 - 1  # up to 999,999,999,999

_CENT = Decimal("0.01")

_ONES: tuple[str, ...] = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)

_TENS: tuple[str, ...] = (
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
)

# Scale words indexed by group (each group is three digits): index 1 -> thousand,
# 2 -> million, 3 -> billion. Index 0 (the units group) has no scale word.
_SCALES: tuple[str, ...] = ("", "thousand", "million", "billion")


def _under_thousand_words(value: int) -> str:
    """Spell an integer in ``1..999`` (never called with 0).

    Args:
        value: An integer strictly between 1 and 999.

    Returns:
        The number in words, e.g. ``"two hundred thirty-four"``.
    """
    parts: list[str] = []
    hundreds, remainder = divmod(value, 100)
    if hundreds:
        parts.append(f"{_ONES[hundreds]} hundred")
    if remainder:
        if remainder < 20:
            parts.append(_ONES[remainder])
        else:
            tens, ones = divmod(remainder, 10)
            parts.append(_TENS[tens] if ones == 0 else f"{_TENS[tens]}-{_ONES[ones]}")
    return " ".join(parts)


def dollars_in_words(dollars: int) -> str:
    """Spell a whole-dollar count in words (no cents, no ``"dollars"`` suffix).

    Args:
        dollars: A non-negative whole-dollar count (0 to 999,999,999,999).

    Returns:
        The count in words, e.g. ``0 -> "zero"``,
        ``1234 -> "one thousand two hundred thirty-four"``.

    Raises:
        ValueError: If ``dollars`` is negative or exceeds :data:`_MAX_DOLLARS`.
    """
    if dollars < 0:
        raise ValueError("Cannot spell a negative dollar amount")
    if dollars > _MAX_DOLLARS:
        raise ValueError(f"Amount too large to spell in words (max {_MAX_DOLLARS})")
    if dollars == 0:
        return _ONES[0]

    # Split into three-digit groups, least significant first.
    groups: list[int] = []
    remaining = dollars
    while remaining:
        remaining, group = divmod(remaining, 1000)
        groups.append(group)

    words: list[str] = []
    for index in range(len(groups) - 1, -1, -1):
        group = groups[index]
        if group == 0:
            continue
        scale = _SCALES[index]
        chunk = _under_thousand_words(group)
        words.append(f"{chunk} {scale}".strip())
    return " ".join(words)


def amount_to_words(amount: Decimal) -> str:
    """Render a monetary amount as a cheque courtesy line.

    Quantises ``amount`` to cents (``ROUND_HALF_UP``, the CRA rule), spells the
    dollar portion in words, capitalises the first letter, and appends the cents
    as an ``NN/100`` fraction — the conventional Canadian cheque form. The word
    ``"dollar"`` is singular only for exactly one dollar.

    Args:
        amount: A non-negative monetary :class:`~decimal.Decimal`.

    Returns:
        The cheque words, e.g. ``"One thousand two hundred thirty-four dollars
        and 56/100"``.

    Raises:
        ValueError: If ``amount`` is negative or too large to spell.
    """
    if amount < 0:
        raise ValueError("Cannot write a cheque for a negative amount")

    quantised = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    dollars = int(quantised)
    cents = int((quantised - dollars) * 100)

    words = dollars_in_words(dollars)
    unit = "dollar" if dollars == 1 else "dollars"
    capitalised = words[0].upper() + words[1:]
    return f"{capitalised} {unit} and {cents:02d}/100"
