"""Tests for the T4 slip / T4 Summary facsimile renderers.

The facsimile is now **coordinate-drawn** (:mod:`payette.output.facsimile_render`):
the CRA form chrome/labels are baked into ``assets/facsimile/t4.json`` /
``t4_summary.json`` and the computed values are overlaid at the form's field
rectangles via the shared fill maps. ``pypdf``'s ``extract_text`` therefore
yields both the form's baked labels and the overlaid values — but reportlab
breaks the baked label glyphs across lines, so label assertions compare against a
whitespace-squashed copy of the text, while overlaid values (the SIN, money in
the fill/facsimile ``dollars<space>cents`` format) appear intact and are checked
against the raw text. Unlike a paystub (which keeps the SIN off it), a T4 slip
legitimately shows the SIN (box 12) — that is asserted here.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pypdf
import pytest

from payette.output.t4 import (
    T4SlipData,
    T4SummaryData,
    render_t4_slips,
    render_t4_summary,
)
from payette.output.t4_xml import OtherInfo


def _slip(**over: object) -> T4SlipData:
    base: dict[str, object] = {
        "tax_year": 2025,
        "employer_name": "Acme Widgets",
        "employer_account": "123456789RP0001",
        "employer_address_lines": ["1 Industrial Rd", "Ottawa, ON  K1A 0A6"],
        "employee_name": "John Smith",
        "employee_first_name": "John",
        "employee_last_name": "Smith",
        "employee_sin": "046454286",
        "employee_address_lines": ["9 Elm Ave"],
        "province_of_employment": "ON",
        "dental_benefit_code": 2,
        "box_14_employment_income": Decimal("52000.00"),
        "box_16_employee_cpp": Decimal("3200.00"),
        "box_16a_employee_cpp2": Decimal("0"),
        "box_18_employee_ei": Decimal("860.00"),
        "box_20_rpp": Decimal("0"),
        "box_22_income_tax": Decimal("8000.00"),
        "box_24_ei_insurable": Decimal("52000.00"),
        "box_26_cpp_pensionable": Decimal("52000.00"),
        "box_44_union_dues": Decimal("0"),
    }
    base.update(over)
    return T4SlipData(**base)  # type: ignore[arg-type]


def _text(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    return "\n".join(page.extract_text() for page in reader.pages)


def _squash(text: str) -> str:
    """Collapse all whitespace so a baked label survives reportlab's glyph splits.

    The coordinate facsimile draws each form label as the published form does —
    reportlab's text extraction then breaks a single caption across several lines
    (e.g. ``"Employment i\\nncome"``). Removing all whitespace re-joins the caption
    so it can be matched as one token, without weakening the assertion.
    """
    return "".join(text.split())


def _page_content(path: Path, page: int = 0) -> bytes:
    """Return the raw drawing operators of one rendered page (for vector checks)."""
    return pypdf.PdfReader(str(path)).pages[page].get_contents().get_data()


def _summary(**over: object) -> T4SummaryData:
    base: dict[str, object] = {
        "tax_year": 2025,
        "employer_name": "Acme Widgets",
        "employer_account": "123456789RP0001",
        "employer_address_lines": ["1 Industrial Rd"],
        "slip_count": 3,
        "total_employment_income": Decimal("156000.00"),
        "total_employee_cpp": Decimal("9600.00"),
        "total_income_tax": Decimal("24000.00"),
        "employer_cpp": Decimal("9600.00"),
        "employer_ei": Decimal("3612.00"),
        "total_reported_deductions": Decimal("48000.00"),
    }
    base.update(over)
    return T4SummaryData(**base)  # type: ignore[arg-type]


def test_render_slips_one_page_per_employee(tmp_path: Path) -> None:
    slips = [
        _slip(employee_last_name="Smith", employee_name="John Smith"),
        _slip(employee_last_name="Jones", employee_name="Amy Jones", employee_sin="193456787"),
    ]
    out = render_t4_slips(slips, tmp_path / "slips.pdf")
    reader = pypdf.PdfReader(str(out))
    assert len(reader.pages) == 2


def test_slip_shows_form_boxes_and_sin(tmp_path: Path) -> None:
    out = render_t4_slips([_slip()], tmp_path / "slip.pdf")
    text = _text(out)
    squashed = _squash(text)
    # The CRA T4 form facsimile is present (its title banner is baked in).
    assert "StatementofRemunerationPaid" in squashed
    assert "2025" in text  # tax year
    # Box values overlay in the fill/facsimile ``dollars<space>cents`` format.
    assert "52000 00" in text  # box 14 employment income
    assert "8000 00" in text  # box 22 income tax
    assert "3200 00" in text  # box 16 employee CPP
    # A T4 legitimately shows the SIN (box 12), grouped NNN NNN NNN.
    assert "046 454 286" in text


def test_render_empty_slips_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No T4 slips"):
        render_t4_slips([], tmp_path / "none.pdf")


def test_render_summary(tmp_path: Path) -> None:
    out = render_t4_summary(_summary(), tmp_path / "summary.pdf")
    reader = pypdf.PdfReader(str(out))
    assert len(reader.pages) == 1  # the T4 Summary is a single page
    text = _text(out)
    # The CRA T4SUM form facsimile is present.
    assert "SummaryofRemunerationPaid" in _squash(text)
    assert "156000 00" in text  # total employment income
    assert "24000 00" in text  # total income tax


# ── Structural facsimile tests ───────────────────────────────────────────────


def test_t4_slip_bilingual_captions_and_values(tmp_path: Path) -> None:
    """The baked bilingual box captions render, alongside the overlaid box values."""
    out = render_t4_slips([_slip()], tmp_path / "slip.pdf")
    text = _text(out)
    squashed = _squash(text)

    # Bilingual captions: an English label and its prescribed French counterpart.
    assert "Employmentincome" in squashed  # box 14 English caption
    assert "Revenusd'emploi" in squashed  # box 14 French caption
    assert "Incometaxdeducted" in squashed  # box 22 English caption

    # Key box values overlay in the ``dollars<space>cents`` format.
    for value in ("52000 00", "8000 00", "3200 00", "860 00"):
        assert value in text, f"box value {value!r} missing from the facsimile"

    assert "Protected B" in text


def test_t4_slip_box28_cpp_exempt_draws_check(tmp_path: Path) -> None:
    """Box 28's CPP/QPP exemption draws a check mark — enabling it changes the page.

    The facsimile renders box 28 as a drawn vector tick (a checkbox has no
    extractable text), so a CPP-exempt slip's page carries extra drawing operators
    that a non-exempt slip's does not.
    """
    exempt = render_t4_slips([_slip(box_28_cpp_exempt=True)], tmp_path / "exempt.pdf")
    plain = render_t4_slips([_slip()], tmp_path / "plain.pdf")
    exempt_ops = _page_content(exempt)
    plain_ops = _page_content(plain)
    assert exempt_ops != plain_ops
    # The extra tick strokes make the exempt page's content stream longer.
    assert len(exempt_ops) > len(plain_ops)


def test_t4_slip_qc_vs_non_qc_box_gating(tmp_path: Path) -> None:
    """A QC slip fills boxes 17/17A/55/56 (not 16/16A); a non-QC slip is the reverse.

    The baked form carries every box label; the province selects which *values*
    are overlaid, so the gating is asserted on the overlaid amounts.
    """
    qc = _slip(
        province_of_employment="QC",
        # A federal box (16) with a distinctive value that must NOT render on a QC slip.
        box_16_employee_cpp=Decimal("9999.00"),
        box_17_employee_qpp=Decimal("3000.00"),
        box_17a_employee_qpp2=Decimal("150.00"),
        box_55_qpip_premiums=Decimal("120.00"),
        box_56_qpip_insurable=Decimal("52000.00"),
    )
    text_qc = _text(render_t4_slips([qc], tmp_path / "qc.pdf"))
    assert "3000 00" in text_qc  # box 17 QPP
    assert "150 00" in text_qc  # box 17A QPP2
    assert "120 00" in text_qc  # box 55 QPIP premiums
    assert "9999 00" not in text_qc  # federal box 16 is suppressed on a QC slip

    # A Quebec-only box (17) with a distinctive value that must NOT render on ON.
    on = _slip(box_17_employee_qpp=Decimal("8888.00"))
    text_on = _text(render_t4_slips([on], tmp_path / "on.pdf"))
    assert "3200 00" in text_on  # box 16 employee CPP renders
    assert "8888 00" not in text_on  # Quebec box 17 is suppressed on a non-QC slip


def test_t4_slip_other_information_value_overlaid(tmp_path: Path) -> None:
    """A supplied Other Information code/amount pair overlays its amount."""
    slip = _slip(other_information=[OtherInfo(code=30, amount=Decimal("600.00"))])
    out = render_t4_slips([slip], tmp_path / "slip.pdf")
    text = _text(out)
    assert "600 00" in text  # Other Information amount (box 30)


def test_t4_slip_no_other_information_leaves_band_empty(tmp_path: Path) -> None:
    """With no Other Information codes, no code/amount value is overlaid.

    The baked form always carries the empty Other Information band, but a slip
    with no codes overlays no amount into it.
    """
    out = render_t4_slips([_slip()], tmp_path / "slip.pdf")
    text = _text(out)
    assert "600 00" not in text  # the Other-Information sentinel amount is absent


def test_t4_summary_employer_and_total_values(tmp_path: Path) -> None:
    """Summary employer-side + total-deductions figures (lines 27/27A/19/80) overlay."""
    summary = _summary(
        total_employee_cpp2=Decimal("450.00"),
        employer_cpp2=Decimal("450.00"),
    )
    out = render_t4_summary(summary, tmp_path / "summary.pdf")
    text = _text(out)
    assert "9600 00" in text  # line 27 employer CPP
    assert "450 00" in text  # line 27A employer CPP2
    assert "3612 00" in text  # line 19 employer EI
    assert "48000 00" in text  # line 80 total deductions reported


def test_t4_summary_proprietor_sin(tmp_path: Path) -> None:
    """The proprietor SIN fills only when supplied — as raw comb digits."""
    with_sin = _summary(proprietor_sins=["046454286"], slip_count=1)
    text_with = _text(render_t4_summary(with_sin, tmp_path / "with_sin.pdf"))
    # The T4SUM proprietor-SIN cells are a comb field: raw nine digits, unspaced.
    assert "046454286" in text_with

    without_sin = _summary(proprietor_sins=[], slip_count=1)
    text_without = _text(render_t4_summary(without_sin, tmp_path / "without_sin.pdf"))
    assert "046454286" not in text_without
