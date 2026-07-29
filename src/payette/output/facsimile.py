# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared reportlab primitives for official-form facsimiles.

Re-typesets the government slips (CRA T4 / T4 Summary, Revenu Québec
RL-1 / Sommaire, Service Canada ROE) so a printed copy *looks like the real
slip* — a boxed grid with numbered boxes, bilingual box labels, and the agency
title block — rather than an ad-hoc layout. This module holds the
drawing primitives every facsimile shares so each renderer supplies only its
per-form **layout constants** (from :mod:`payette.output.layouts`) and the
computed values; the primitives never invent a figure and read no
database (rendering stays pure).

Approach: **faithful re-typeset**, no
agency PDF template bundled or fetched, so there is no Crown-copyright
redistribution question. Fonts are the reportlab base-14 ``Helvetica`` family
(``WinAnsi`` covers French-Canadian accents) — no external font is bundled.

The core primitive is :func:`numbered_box`, which draws one official-style box:
a bilingual caption above a bordered field whose small shaded tab carries the
box number, exactly as the prescribed slips present each box. :func:`box_grid`
lays boxes out in the official two-column arrangement.
"""

from __future__ import annotations

from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, Table, TableStyle

BASE_FONT = "Helvetica"
BOLD_FONT = "Helvetica-Bold"

# Facsimile palette — the muted greys/black-rule look of a real slip, not the
# app's earlier coloured styling. Kept here so every form matches.
_RULE = colors.HexColor("#333333")
_BOX_BG = colors.HexColor("#ffffff")
_TAB_BG = colors.HexColor("#e8e8e8")
_FR_GREY = colors.HexColor("#555555")
_NOTE_GREY = colors.HexColor("#777777")


def form_styles() -> dict[str, ParagraphStyle]:
    """Return the shared paragraph styles used across every form facsimile.

    Keys: ``agency`` (top agency line), ``title`` (slip title), ``year`` (large
    year), ``caption`` (a box's bilingual label), ``value`` (a box's amount/text
    field), ``number`` (the small box-number tab), ``ident`` (name/address block
    text), ``ident_head`` (its bold caption), ``section`` (a band heading), and
    ``note`` (the fine-print footnote).
    """
    sheet = getSampleStyleSheet()
    return {
        "agency": ParagraphStyle(
            "FacAgency",
            parent=sheet["Normal"],
            fontName=BOLD_FONT,
            fontSize=8,
            textColor=_FR_GREY,
            leading=10,
        ),
        "title": ParagraphStyle(
            "FacTitle",
            parent=sheet["Normal"],
            fontName=BOLD_FONT,
            fontSize=13,
            leading=15,
        ),
        "year": ParagraphStyle(
            "FacYear",
            parent=sheet["Normal"],
            fontName=BOLD_FONT,
            fontSize=18,
            alignment=1,
            leading=20,
        ),
        "caption": ParagraphStyle(
            "FacCaption",
            parent=sheet["Normal"],
            fontName=BASE_FONT,
            fontSize=6.5,
            leading=7.5,
        ),
        "value": ParagraphStyle(
            "FacValue",
            parent=sheet["Normal"],
            fontName=BASE_FONT,
            fontSize=9,
            leading=11,
            alignment=2,
        ),
        "value_left": ParagraphStyle(
            "FacValueLeft",
            parent=sheet["Normal"],
            fontName=BASE_FONT,
            fontSize=9,
            leading=11,
        ),
        "number": ParagraphStyle(
            "FacNumber",
            parent=sheet["Normal"],
            fontName=BOLD_FONT,
            fontSize=7,
            alignment=1,
            leading=8,
        ),
        "ident": ParagraphStyle(
            "FacIdent",
            parent=sheet["Normal"],
            fontName=BASE_FONT,
            fontSize=9,
            leading=12,
        ),
        "ident_head": ParagraphStyle(
            "FacIdentHead",
            parent=sheet["Normal"],
            fontName=BASE_FONT,
            fontSize=6.5,
            textColor=_FR_GREY,
            leading=8,
        ),
        "section": ParagraphStyle(
            "FacSection",
            parent=sheet["Normal"],
            fontName=BOLD_FONT,
            fontSize=8,
            textColor=_FR_GREY,
            leading=10,
        ),
        "protected": ParagraphStyle(
            "FacProtected",
            parent=sheet["Normal"],
            fontName=BOLD_FONT,
            fontSize=8,
            alignment=2,
            leading=9,
        ),
        "note": ParagraphStyle(
            "FacNote",
            parent=sheet["Normal"],
            fontName=BASE_FONT,
            fontSize=7,
            textColor=_NOTE_GREY,
            leading=9,
        ),
    }


def _caption(label_en: str, label_fr: str, styles: dict[str, ParagraphStyle]) -> Paragraph:
    """Build a box's bilingual caption (English over lighter French)."""
    fr = f"<br/><font color='#555555'>{label_fr}</font>" if label_fr else ""
    return Paragraph(f"{label_en}{fr}", styles["caption"])


def numbered_box(
    number: str,
    label_en: str,
    label_fr: str,
    value: str,
    styles: dict[str, ParagraphStyle],
    *,
    width: float,
    align_left: bool = False,
) -> Table:
    """Draw one official-style numbered box (caption over a numbered field).

    Reproduces the prescribed-slip box: the bilingual caption sits above a
    bordered field whose small shaded left tab carries the box number and whose
    body holds the value. Used for every money/text box on the T4, RL-1, and
    Summary facsimiles.

    Args:
        number: The box number/letter as printed (e.g. ``"14"``, ``"16A"``, ``"A"``).
        label_en: English caption (the prescribed English label).
        label_fr: French caption (the prescribed French label); ``""`` to omit.
        value: The pre-formatted value string (money already via
            :func:`payette.formatting.money`; never a float).
        styles: The shared :func:`form_styles` mapping.
        width: Total box width in points.
        align_left: Right-align the value (money) by default; set for text fields.

    Returns:
        A styled reportlab :class:`Table` sized to ``width``.
    """
    value_style = styles["value_left"] if align_left else styles["value"]
    tab_w = 0.34 * inch
    field = Table(
        [[Paragraph(number, styles["number"]), Paragraph(value or "&nbsp;", value_style)]],
        colWidths=[tab_w, width - tab_w],
    )
    field.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, 0), _TAB_BG),
                ("BACKGROUND", (1, 0), (1, 0), _BOX_BG),
                ("BOX", (0, 0), (-1, -1), 0.75, _RULE),
                ("LINEAFTER", (0, 0), (0, 0), 0.5, _RULE),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (0, 0), 1),
                ("RIGHTPADDING", (0, 0), (0, 0), 1),
                ("LEFTPADDING", (1, 0), (1, 0), 5),
                ("RIGHTPADDING", (1, 0), (1, 0), 5),
            ]
        )
    )
    box = Table([[_caption(label_en, label_fr, styles)], [field]], colWidths=[width])
    box.setStyle(
        TableStyle(
            [
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (0, 0), 1),
                ("BOTTOMPADDING", (0, 1), (0, 1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return box


def box_grid(cells: list[Table], columns: int, col_width: float) -> Table:
    """Lay a flat list of :func:`numbered_box` cells into a fixed-column grid.

    Pads the final row so every row has ``columns`` cells (the official slips are
    a regular grid). Returns a borderless container ``Table`` — each cell carries
    its own border.

    Args:
        cells: The boxes in official reading order (row-major).
        columns: Boxes per row (2 on the T4/RL-1 body).
        col_width: Column width in points.

    Returns:
        The assembled grid :class:`Table`.
    """
    rows: list[list[object]] = []
    for start in range(0, len(cells), columns):
        row: list[object] = list(cells[start : start + columns])
        while len(row) < columns:
            row.append("")
        rows.append(row)
    grid = Table(rows, colWidths=[col_width] * columns, hAlign="LEFT")
    grid.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return grid


def identity_box(
    caption: str,
    lines: list[str],
    styles: dict[str, ParagraphStyle],
    *,
    width: float,
) -> Table:
    """Draw a bordered name/address box with a small grey caption on top.

    Args:
        caption: The box caption (e.g. ``"Employer's name and address"``).
        lines: The already-formatted text lines (empty lines are dropped).
        styles: The shared :func:`form_styles` mapping.
        width: Box width in points.

    Returns:
        A bordered :class:`Table` holding the caption and the block text.
    """
    text = "<br/>".join(line for line in lines if line) or "&nbsp;"
    inner = [
        [Paragraph(caption, styles["ident_head"])],
        [Paragraph(text, styles["ident"])],
    ]
    box = Table(inner, colWidths=[width])
    box.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.75, _RULE),
                ("LINEBELOW", (0, 0), (0, 0), 0.5, colors.HexColor("#cccccc")),
                ("BACKGROUND", (0, 0), (0, 0), _TAB_BG),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return box


def title_banner(
    agency: str,
    title_en: str,
    title_fr: str,
    year: str | None,
    styles: dict[str, ParagraphStyle],
    *,
    width: float,
) -> Table:
    """Build the agency title block: agency line + bilingual title (+ year box).

    Args:
        agency: The issuing agency line (e.g. ``"Canada Revenue Agency"``).
        title_en: English form title.
        title_fr: French form title.
        year: The tax year as a string, or ``None`` to omit the year box.
        styles: The shared :func:`form_styles` mapping.
        width: Available width in points.

    Returns:
        A borderless header :class:`Table`.
    """
    title_para = Paragraph(
        f"<b>{title_en}</b><br/><font size=9 color='#555555'>{title_fr}</font>", styles["title"]
    )
    left = Table(
        [[Paragraph(agency, styles["agency"])], [title_para]],
        colWidths=[width * 0.8 if year else width],
    )
    left.setStyle(
        TableStyle(
            [
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (0, 0), 2),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    if year is None:
        return left
    year_box = numbered_box("", "Year", "Année", year, styles, width=width * 0.18)
    banner = Table([[left, year_box]], colWidths=[width * 0.8, width * 0.2])
    banner.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (0, 0), "BOTTOM"),
                ("VALIGN", (1, 0), (1, 0), "BOTTOM"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return banner
