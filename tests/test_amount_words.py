"""Unit tests for the cheque amount-in-words converter (§9.2).

A money path: exhaustively exercise boundaries — zero,
singular dollar, teens, tens, the hundred/thousand/million/billion scale words,
exact rounding at the half-cent, and the negative/too-large guards.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from payette.output.amount_words import amount_to_words, dollars_in_words


class TestDollarsInWords:
    def test_zero(self) -> None:
        assert dollars_in_words(0) == "zero"

    @pytest.mark.parametrize(
        ("value", "words"),
        [
            (1, "one"),
            (7, "seven"),
            (11, "eleven"),
            (15, "fifteen"),
            (19, "nineteen"),
            (20, "twenty"),
            (21, "twenty-one"),
            (42, "forty-two"),
            (99, "ninety-nine"),
            (100, "one hundred"),
            (101, "one hundred one"),
            (234, "two hundred thirty-four"),
            (999, "nine hundred ninety-nine"),
            (1000, "one thousand"),
            (1234, "one thousand two hundred thirty-four"),
            (10000, "ten thousand"),
            (100000, "one hundred thousand"),
            (1000000, "one million"),
            (1000000000, "one billion"),
        ],
    )
    def test_various(self, value: int, words: str) -> None:
        assert dollars_in_words(value) == words

    def test_skips_empty_groups(self) -> None:
        # 1,000,001 has an empty thousands group; it must not read "one thousand".
        assert dollars_in_words(1_000_001) == "one million one"

    def test_negative_rejected(self) -> None:
        with pytest.raises(ValueError, match="negative"):
            dollars_in_words(-1)

    def test_too_large_rejected(self) -> None:
        with pytest.raises(ValueError, match="too large"):
            dollars_in_words(10**12)


class TestAmountToWords:
    def test_zero(self) -> None:
        assert amount_to_words(Decimal("0.00")) == "Zero dollars and 00/100"

    def test_singular_dollar(self) -> None:
        assert amount_to_words(Decimal("1.00")) == "One dollar and 00/100"

    def test_capitalises_first_letter(self) -> None:
        assert amount_to_words(Decimal("42.00")).startswith("Forty-two dollars")

    def test_typical_cheque(self) -> None:
        assert (
            amount_to_words(Decimal("1234.56"))
            == "One thousand two hundred thirty-four dollars and 56/100"
        )

    def test_cents_only(self) -> None:
        assert amount_to_words(Decimal("0.05")) == "Zero dollars and 05/100"

    def test_rounds_half_up_to_next_cent(self) -> None:
        # 0.005 rounds up to 0.01 (ROUND_HALF_UP, the CRA rule).
        assert amount_to_words(Decimal("0.005")) == "Zero dollars and 01/100"

    def test_rounds_dollars_at_boundary(self) -> None:
        # 0.995 -> 1.00: a whole dollar, singular, zero cents.
        assert amount_to_words(Decimal("0.995")) == "One dollar and 00/100"

    def test_large_amount(self) -> None:
        assert amount_to_words(Decimal("1000000.00")) == "One million dollars and 00/100"

    def test_negative_rejected(self) -> None:
        with pytest.raises(ValueError, match="negative"):
            amount_to_words(Decimal("-1.00"))
