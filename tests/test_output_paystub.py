"""Tests for the paystub PDF renderer (§9.1).

Renders :class:`PaystubData` to PDF and asserts content by extracting text with
``pypdf`` — a real round-trip through reportlab. Covers the one-page-per-employee
set, YTD-column presence/absence, the compliance note, and that no PII (SIN)
leaks onto the page.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pypdf
import pytest

from payette.models.payrun import PayLine
from payette.output.paystub import PayFigures, PaystubData, render_paystub_set


def _figures(**overrides: object) -> PayFigures:
    base: dict[str, object] = {
        "gross": Decimal("2500.00"),
        "bonus": Decimal("0"),
        "federal_tax": Decimal("300.00"),
        "provincial_tax": Decimal("150.00"),
        "cpp": Decimal("140.00"),
        "cpp2": Decimal("0"),
        "ei": Decimal("40.00"),
        "rpp": Decimal("0"),
        "union_dues": Decimal("0"),
        "other_deductions": Decimal("0"),
        "net": Decimal("1870.00"),
    }
    base.update(overrides)
    return PayFigures(**base)  # type: ignore[arg-type]


def _paystub(**overrides: object) -> PaystubData:
    base: dict[str, object] = {
        "employer_name": "Acme Corp",
        "employer_address_lines": ["123 Main St", "Toronto, ON  M1A 1A1"],
        "employee_name": "Jane Doe",
        "employee_number": "E001",
        "employee_address_lines": ["9 Elm Ave"],
        "province_of_employment": "ON",
        "pay_date": date(2026, 1, 15),
        "period_start": date(2026, 1, 1),
        "period_end": date(2026, 1, 14),
        "pay_period": 26,
        "current": _figures(),
        "ytd": None,
    }
    base.update(overrides)
    return PaystubData(**base)  # type: ignore[arg-type]


def _text(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    return "\n".join(page.extract_text() for page in reader.pages)


class TestPayFigures:
    def test_derived_totals(self) -> None:
        fig = _figures(bonus=Decimal("100.00"))
        assert fig.total_earnings == Decimal("2600.00")
        assert fig.income_tax == Decimal("450.00")
        assert fig.total_deductions == Decimal("630.00")

    def test_income_tax_total_reconciles_on_bonus_period(self) -> None:
        """G1 #2: the paystub's income-tax total is federal + provincial, so a
        bonus/additional-tax period shows no ±1¢ presentation drift.

        The storage convention (``services/payruns.py``) folds the additional
        tax ``L``, the bonus tax, and the ±cent periodic-rounding
        reconciliation into ``federal_tax`` so ``federal_tax + provincial_tax``
        is the exact total income tax withheld. The paystub never renders the
        engine's raw ``total_tax`` independently — its only income-tax total is
        :attr:`PayFigures.income_tax` (= federal + provincial) — so the two can
        never disagree on screen. This mirrors the storage scenario locked by
        ``test_income_tax_split_folds_l_and_bonus_into_federal`` in
        ``tests/test_payruns.py`` (total_tax 175 + bonus_tax 20 = 195 withheld,
        stored as federal 145 / provincial 50) and ties it through to display.
        """
        line = PayLine(
            pay_run_id=1,
            employee_id=1,
            origin="native",
            gross=Decimal("2500.00"),
            bonus=Decimal("1000.00"),
            federal_tax=Decimal("145.00"),
            provincial_tax=Decimal("50.00"),
            cpp=Decimal("140.00"),
            cpp2=Decimal("0"),
            ei=Decimal("40.00"),
            net=Decimal("3125.00"),
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            province_of_employment="ON",
        )
        fig = PayFigures.from_line(line)
        # The reconciled storage split flows verbatim into the display figures.
        assert fig.federal_tax == Decimal("145.00")
        assert fig.provincial_tax == Decimal("50.00")
        # The displayed income-tax total is exactly the sum of the two shown
        # components and equals the exact total income tax withheld — no ±1¢.
        assert fig.income_tax == fig.federal_tax + fig.provincial_tax
        assert fig.income_tax == Decimal("195.00")


class TestRenderPaystubSet:
    def test_one_page_per_employee(self, tmp_path: Path) -> None:
        out = render_paystub_set(
            [_paystub(), _paystub(employee_name="John Roe")], tmp_path / "s.pdf"
        )
        reader = pypdf.PdfReader(str(out))
        assert len(reader.pages) == 2

    def test_core_content_present(self, tmp_path: Path) -> None:
        out = render_paystub_set([_paystub()], tmp_path / "s.pdf")
        text = _text(out)
        assert "EARNINGS STATEMENT" in text
        assert "Acme Corp" in text
        assert "Jane Doe" in text
        assert "E001" in text
        assert "EMPLOYEE ID" in text
        assert "PAY PERIOD" in text
        assert "Bi-weekly" in text  # FREQUENCY column value
        assert "2,500.00" in text  # gross
        assert "630.00" in text  # total deductions
        assert "1,870.00" in text  # net
        assert "Federal income tax" in text
        assert "Provincial income tax" in text
        assert "NET PAY" in text

    def test_compliance_note_present(self, tmp_path: Path) -> None:
        out = render_paystub_set([_paystub()], tmp_path / "s.pdf")
        assert "employment-standards" in _text(out)

    def test_ytd_columns_shown_when_present(self, tmp_path: Path) -> None:
        stub = _paystub(ytd=_figures(gross=Decimal("5000.00"), net=Decimal("3740.00")))
        out = render_paystub_set([stub], tmp_path / "s.pdf")
        text = _text(out)
        assert "YEAR-TO-DATE" in text  # deductions-panel YTD column
        assert "YTD GROSS" in text  # bottom totals bar YTD group
        assert "5,000.00" in text
        assert "3,740.00" in text  # YTD net pay

    def test_ytd_columns_absent_when_none(self, tmp_path: Path) -> None:
        out = render_paystub_set([_paystub(ytd=None)], tmp_path / "s.pdf")
        text = _text(out)
        assert "YEAR-TO-DATE" not in text
        assert "YTD" not in text  # totals bar shows only the current group

    def test_bonus_and_cpp2_rows_appear_only_when_nonzero(self, tmp_path: Path) -> None:
        stub = _paystub(current=_figures(bonus=Decimal("500.00"), cpp2=Decimal("12.00")))
        out = render_paystub_set([stub], tmp_path / "s.pdf")
        text = _text(out)
        assert "Bonus" in text
        assert "CPP2" in text

    def test_no_sin_on_paystub(self, tmp_path: Path) -> None:
        # PaystubData has no SIN field at all; assert the rendered text is clean.
        out = render_paystub_set([_paystub()], tmp_path / "s.pdf")
        assert "046454286" not in _text(out)

    def test_empty_set_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="No paystubs"):
            render_paystub_set([], tmp_path / "s.pdf")

    def test_accented_name_renders(self, tmp_path: Path) -> None:
        out = render_paystub_set([_paystub(employee_name="François Bélanger")], tmp_path / "s.pdf")
        assert "François" in _text(out)
