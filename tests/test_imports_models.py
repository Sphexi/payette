"""Unit tests for the import domain models (``models/imports``).

Cover the one enforced invariant on an imported line — net reconciliation — plus
money coercion (never float), the batch source guard, and the parse-result
helpers. No database is needed: these are pure model tests.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from payette.models.imports import (
    ImportBatch,
    ImportedLineInput,
    ParseResult,
    RowError,
)


class TestImportedLineInput:
    def test_reconciling_line_is_accepted(self) -> None:
        line = ImportedLineInput(
            employee_id=1,
            pay_date=date(2026, 1, 31),
            gross=Decimal("2000.00"),
            federal_tax=Decimal("300.00"),
            cpp=Decimal("120.00"),
            ei=Decimal("30.00"),
            net=Decimal("1550.00"),
        )
        assert line.total_deductions == Decimal("450.00")
        assert line.expected_net == Decimal("1550.00")

    def test_non_reconciling_net_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="does not equal"):
            ImportedLineInput(
                employee_id=1,
                pay_date=date(2026, 1, 31),
                gross=Decimal("2000.00"),
                federal_tax=Decimal("300.00"),
                net=Decimal("1550.00"),  # should be 1700.00
            )

    def test_bonus_is_included_in_reconciliation(self) -> None:
        line = ImportedLineInput(
            employee_id=1,
            pay_date=date(2026, 1, 31),
            gross=Decimal("1000.00"),
            bonus=Decimal("500.00"),
            federal_tax=Decimal("200.00"),
            net=Decimal("1300.00"),
        )
        assert line.expected_net == line.net

    def test_money_strings_coerce_to_decimal(self) -> None:
        line = ImportedLineInput.model_validate(
            {
                "employee_id": 1,
                "pay_date": date(2026, 1, 31),
                "gross": "1,234.56",
                "federal_tax": "$34.56",
                "net": "1200.00",
            }
        )
        assert line.gross == Decimal("1234.56")
        assert line.federal_tax == Decimal("34.56")
        assert isinstance(line.net, Decimal)

    def test_negative_adjustment_line_reconciles(self) -> None:
        # A transcribed correction may carry negative figures; it must still agree.
        line = ImportedLineInput(
            employee_id=1,
            pay_date=date(2026, 6, 30),
            gross=Decimal("-100.00"),
            federal_tax=Decimal("-15.00"),
            net=Decimal("-85.00"),
        )
        assert line.expected_net == line.net

    def test_unsupported_pay_period_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ImportedLineInput(
                employee_id=1,
                pay_date=date(2026, 1, 31),
                pay_period=13,
                gross=Decimal("100.00"),
                net=Decimal("100.00"),
            )


class TestImportBatch:
    def test_valid_source_accepted(self) -> None:
        batch = ImportBatch(source="quickbooks", tax_year=2026, imported_at=datetime(2026, 7, 1))
        assert batch.source == "quickbooks"

    def test_invalid_source_rejected(self) -> None:
        with pytest.raises(ValidationError, match="source must be one of"):
            ImportBatch(source="excel", tax_year=2026, imported_at=datetime(2026, 7, 1))


class TestParseResult:
    def test_ok_is_true_when_no_errors(self) -> None:
        result = ParseResult(lines=[], errors=[])
        assert result.ok is True

    def test_ok_is_false_with_errors(self) -> None:
        result = ParseResult(errors=[RowError(row_number=2, message="bad")])
        assert result.ok is False
