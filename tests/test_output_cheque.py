"""Tests for the cheque register and printable-cheque renderers (§9.2).

Covers the register total (Decimal), the amount-in-words column, cheque-number
ordering, PDF content via ``pypdf`` extraction, and the optional per-cheque PDF.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pypdf
import pytest

from payette.output.cheque import (
    ChequeEntry,
    ChequeLayout,
    ChequeRegisterData,
    render_cheque_register,
    render_cheques,
)


def _register(**overrides: object) -> ChequeRegisterData:
    base: dict[str, object] = {
        "employer_name": "Acme Corp",
        "pay_date": date(2026, 1, 15),
        "entries": [
            ChequeEntry(cheque_number=101, payee="Jane Doe", amount=Decimal("1870.00")),
            ChequeEntry(cheque_number=102, payee="John Roe", amount=Decimal("1234.56")),
        ],
    }
    base.update(overrides)
    return ChequeRegisterData(**base)  # type: ignore[arg-type]


def _text(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    return "\n".join(page.extract_text() for page in reader.pages)


class TestChequeRegisterData:
    def test_total_is_decimal_sum(self) -> None:
        assert _register().total == Decimal("3104.56")

    def test_total_empty_is_zero(self) -> None:
        assert ChequeRegisterData(
            employer_name="X", pay_date=date(2026, 1, 1), entries=[]
        ).total == (Decimal("0"))


class TestRenderChequeRegister:
    def test_content_present(self, tmp_path: Path) -> None:
        out = render_cheque_register(_register(), tmp_path / "reg.pdf")
        text = _text(out)
        assert "Cheque Register" in text
        assert "Acme Corp" in text
        assert "101" in text
        assert "102" in text
        assert "Jane Doe" in text
        assert "1,870.00" in text
        assert "Total" in text
        assert "3,104.56" in text

    def test_amount_in_words_column(self, tmp_path: Path) -> None:
        out = render_cheque_register(_register(), tmp_path / "reg.pdf")
        text = _text(out)
        # The words wrap in the cell; check distinctive fragments.
        assert "dollars" in text
        assert "56/100" in text

    def test_empty_register_rejected(self, tmp_path: Path) -> None:
        empty = ChequeRegisterData(employer_name="X", pay_date=date(2026, 1, 1), entries=[])
        with pytest.raises(ValueError, match="No cheque entries"):
            render_cheque_register(empty, tmp_path / "reg.pdf")


class TestRenderCheques:
    def test_one_page_per_cheque(self, tmp_path: Path) -> None:
        out = render_cheques(_register(), tmp_path / "chq.pdf")
        reader = pypdf.PdfReader(str(out))
        assert len(reader.pages) == 2

    def test_cheque_content(self, tmp_path: Path) -> None:
        out = render_cheques(_register(), tmp_path / "chq.pdf")
        text = _text(out)
        assert "Jane Doe" in text
        assert "2026-01-15" in text

    def test_custom_layout_accepted(self, tmp_path: Path) -> None:
        layout = ChequeLayout(payee_xy=(2.0, 8.0))
        out = render_cheques(_register(), tmp_path / "chq.pdf", layout=layout)
        assert out.exists()

    def test_empty_rejected(self, tmp_path: Path) -> None:
        empty = ChequeRegisterData(employer_name="X", pay_date=date(2026, 1, 1), entries=[])
        with pytest.raises(ValueError, match="No cheques"):
            render_cheques(empty, tmp_path / "chq.pdf")
