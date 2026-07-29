"""Tests for the RL-1 (Relevé 1) PDF facsimile renderer (§26 — coordinate-drawn).

:mod:`payette.output.rl1_pdf` renders the RL-1 slip facsimile by coordinate-
drawing the baked ``assets/facsimile/rl1.json`` form chrome and overlaying the
computed values through the shared RL-1 fill map. It is slip-only (one page per
RL-1 slip); the RLZ-1.S Sommaire is not part of this facsimile. This mirrors
:mod:`tests.test_output_t4`: reportlab breaks the baked French-primary labels
across lines, so label assertions compare against a whitespace-squashed copy of
the extracted text, while overlaid values (the SIN, money in the
``dollars<space>cents`` format) appear intact in the raw text.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pypdf
import pytest

from payette.models.rl1 import RL1Slip, RL1Summary
from payette.output.rl1_pdf import render_rl1_pdf
from payette.output.rl1_xml import RL1Return


def _slip(**over: object) -> RL1Slip:
    base: dict[str, object] = {
        "slip_type_code": "R",
        "last_name": "Tremblay",
        "first_name": "Marie",
        "sin": "046454286",
        "address_line1": "9 Rue Principale",
        "city": "Montréal",
        "province_code": "QC",
        "postal_code": "H2X1Y4",
        "box_a_employment_income": Decimal("50000.00"),
        "box_ba_qpp_contribution": Decimal("3000.00"),
        "box_bb_qpp2_contribution": Decimal("150.00"),
        "box_c_ei_premium": Decimal("800.00"),
        "box_d_rpp_contribution": Decimal("500.00"),
        "box_e_quebec_income_tax": Decimal("4000.00"),
        "box_f_union_dues": Decimal("250.00"),
        "box_g_qpp_pensionable_salary": Decimal("50000.00"),
        "box_h_qpip_premium": Decimal("220.00"),
        "box_i_qpip_eligible_salary": Decimal("50000.00"),
    }
    base.update(over)
    return RL1Slip(**base)  # type: ignore[arg-type]


def _summary(**over: object) -> RL1Summary:
    base: dict[str, object] = {
        "tax_year": 2025,
        "slip_count": 1,
        "total_quebec_income_tax": Decimal("4000.00"),
        "qpp_employee": Decimal("3000.00"),
        "qpp_employer": Decimal("3000.00"),
        "qpp2_employee": Decimal("150.00"),
        "qpp2_employer": Decimal("150.00"),
        "qpip_employee": Decimal("220.00"),
        "qpip_employer": Decimal("310.00"),
    }
    base.update(over)
    return RL1Summary(**base)  # type: ignore[arg-type]


def _return(slips: list[RL1Slip] | None = None) -> RL1Return:
    return RL1Return(slips=slips or [_slip()], summary=_summary())


def _text(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    return "\n".join(page.extract_text() for page in reader.pages)


def _squash(text: str) -> str:
    """Collapse all whitespace so a baked label survives reportlab's glyph splits."""
    return "".join(text.split())


def test_render_rl1_pdf_one_page_per_slip(tmp_path: Path) -> None:
    """One page per RL-1 slip (the facsimile is slip-only — no Sommaire page)."""
    out = render_rl1_pdf(_return(), tmp_path / "rl1.pdf")
    reader = pypdf.PdfReader(str(out))
    assert len(reader.pages) == 1


def test_render_rl1_pdf_two_slips_page_count(tmp_path: Path) -> None:
    """Page count equals the slip count (one facsimile page per RL-1 slip)."""
    slips = [
        _slip(last_name="Tremblay", first_name="Marie", sin="046454286"),
        _slip(last_name="Gagnon", first_name="Luc", sin="193456787"),
    ]
    out = render_rl1_pdf(_return(slips), tmp_path / "rl1.pdf")
    reader = pypdf.PdfReader(str(out))
    assert len(reader.pages) == len(slips)


def test_rl1_slip_boxes_and_captions(tmp_path: Path) -> None:
    """The baked French-primary captions render, alongside the overlaid box values."""
    out = render_rl1_pdf(_return(), tmp_path / "rl1.pdf")
    text = _text(out)
    squashed = _squash(text)

    # RL-1 is a French-primary form: the RELEVÉ 1 banner and box A's French caption.
    assert "RELEV" in squashed  # "RELEVÉ 1" banner (accent-agnostic)
    assert "Revenusd'emploi" in squashed  # box A French caption

    # Key box values overlay in the ``dollars<space>cents`` format.
    assert "50000 00" in text  # box A employment income
    assert "3000 00" in text  # box B.A QPP contribution
    assert "800 00" in text  # box C EI premium
    assert "4000 00" in text  # box E Quebec income tax


def test_rl1_slip_shows_sin(tmp_path: Path) -> None:
    """The RL-1 slip legitimately shows the SIN — raw comb digits."""
    out = render_rl1_pdf(_return(), tmp_path / "rl1.pdf")
    text = _text(out)
    # The RL-1 ``nas`` field is a nine-cell comb: the raw digits, unspaced.
    assert "046454286" in text


def test_rl1_slip_shows_employer_name(tmp_path: Path) -> None:
    """The employer identity (payer box) flows through to the RL-1 facsimile."""
    out = render_rl1_pdf(
        _return(),
        tmp_path / "rl1.pdf",
        employer_name="Fromagerie Quebecoise",
        employer_line1="1 Rue de l'Usine",
        employer_city="Quebec",
        employer_province="QC",
        employer_postal="G1A1A1",
    )
    squashed = _squash(_text(out))
    assert "FromagerieQuebecoise" in squashed


def test_render_rl1_pdf_empty_slips_raises(tmp_path: Path) -> None:
    """render_rl1_pdf refuses to render a submission with no slips.

    ``RL1Return`` itself requires at least one slip (a model_validator refuses
    construction), so the empty-input guard inside render_rl1_pdf is exercised
    with a lightweight stand-in exposing only the ``.slips`` attribute the
    function checks before it ever touches ``.summary``.
    """

    class _EmptyReturn:
        slips: ClassVar[list[object]] = []
        summary = None

    with pytest.raises(ValueError, match="No RL-1 slips"):
        render_rl1_pdf(_EmptyReturn(), tmp_path / "none.pdf")  # type: ignore[arg-type]


def test_rl1_return_model_refuses_empty_slips() -> None:
    """The RL1Return value object itself refuses an empty slip list."""
    with pytest.raises(Exception, match="at least one slip"):
        RL1Return(slips=[], summary=_summary())
