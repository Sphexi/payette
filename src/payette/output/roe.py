# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Record of Employment (ROE) PDF rendering.

Renders a **facsimile of Service Canada's Record of Employment / Relevé
d'emploi** — the official numbered-block form redrawn in reportlab: an agency
title block, bilingual numbered boxes in the prescribed reading order, and the
block-15C insurable-earnings-by-pay-period grid, using the shared primitives in
:mod:`payette.output.facsimile` and the layout constants in
:mod:`payette.output.layouts.roe` (replacing an earlier two-column *data-entry
sheet* — "transcribe these values into ROE Web").

This PDF is the operator's/employee's reference copy; the **legal filing** is the
machine-readable ROE Web payroll-extract XML (built separately and **frozen** —
this module never touches it). Payette generates the file and submits nothing:
the operator keys or bulk-uploads the ROE themselves.

Rendering is **pure** — logic lives in ``output/``: it
takes a validated :class:`~payette.models.roe.RoeData` and writes a PDF; it reads
no database, touches no Qt widgets, and logs nothing. All monetary values are
:class:`~decimal.Decimal` and render through the canonical
:func:`payette.formatting.money`; no float enters a render path. Every rendered
value already exists on the data object — nothing is recomputed. A ROE
legitimately carries the employee's SIN (block 8) — one of the specific artifacts
the SIN belongs on; banking details never appear.

Fonts: the reportlab standard base-14 ``Helvetica`` family (no external files);
``WinAnsi`` covers French-Canadian accents.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from payette.formatting import format_sin, money
from payette.models.roe import ROE_REASON_CODES, RoeData
from payette.output import facsimile
from payette.output.layouts import roe as layout

_MARGIN = 0.55 * inch
_CONTENT_WIDTH = letter[0] - 2 * _MARGIN

# Facsimile palette for the block-15C grid, matching the muted-grey look of the
# shared primitives (kept local so the renderer stays a pure user of them).
_RULE = colors.HexColor("#333333")
_TAB_BG = colors.HexColor("#e8e8e8")
_GRID = colors.HexColor("#dddddd")


def _hours(value: Decimal | None) -> str:
    """Format an insurable-hours quantity, or a dash when not recorded."""
    return "—" if value is None else f"{value:,.2f}"


def _date(value: date | None) -> str:
    """Format a date as ISO ``YYYY-MM-DD``, or a dash when absent."""
    return "—" if value is None else value.isoformat()


def _optional_money(value: Decimal | None) -> str:
    """Format an optional separation payment, or an empty box when unset."""
    return "" if value is None else money(value)


def _reason_text(roe: RoeData) -> str:
    """Return the block-16 reason as ``letter — description``."""
    return f"{roe.reason_code} — {ROE_REASON_CODES.get(roe.reason_code, '')}"


def _box(
    block: layout.Block,
    value: str,
    styles: dict[str, ParagraphStyle],
    width: float,
    *,
    align_left: bool = True,
) -> Table:
    """Draw one ROE block as a numbered facsimile box (text left-aligned by default)."""
    return facsimile.numbered_box(
        block.number,
        block.label_en,
        block.label_fr,
        value,
        styles,
        width=width,
        align_left=align_left,
    )


def _identity_band(roe: RoeData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the issuer + employee identity band (blocks 1/3/4/5/6/8/9)."""
    two_col = _CONTENT_WIDTH / 2
    box_w = two_col - 6

    top = facsimile.box_grid(
        [
            _box(
                layout.BLOCK_1_SERIAL,
                roe.serial_number or "(assigned by Service Canada)",
                styles,
                box_w,
            ),
            _box(layout.BLOCK_5_CRA_ACCOUNT, roe.payroll_account or "", styles, box_w),
            _box(layout.BLOCK_3_PAYROLL_REFERENCE, roe.payroll_reference or "", styles, box_w),
            _box(layout.BLOCK_6_PAY_PERIOD_TYPE, roe.pay_period_type, styles, box_w),
        ],
        columns=2,
        col_width=two_col,
    )

    employer_lines = [f"<b>{roe.employer_name}</b>"]
    if roe.employer_address:
        employer_lines.append(roe.employer_address)
    employer = facsimile.identity_box(
        f"Block {layout.BLOCK_4_EMPLOYER.number} — {layout.BLOCK_4_EMPLOYER.label_en} / "
        f"{layout.BLOCK_4_EMPLOYER.label_fr}",
        employer_lines,
        styles,
        width=_CONTENT_WIDTH,
    )

    middle = f" {roe.employee_middle_name}" if roe.employee_middle_name else ""
    employee_lines = [
        f"<b>{roe.employee_first_name}{middle} {roe.employee_last_name}</b>",
    ]
    if roe.employee_address:
        employee_lines.append(roe.employee_address)
    employee = facsimile.identity_box(
        f"Block {layout.BLOCK_9_EMPLOYEE.number} — {layout.BLOCK_9_EMPLOYEE.label_en} / "
        f"{layout.BLOCK_9_EMPLOYEE.label_fr}",
        employee_lines,
        styles,
        width=_CONTENT_WIDTH,
    )

    sin_box = _box(layout.BLOCK_8_SIN, format_sin(roe.employee_sin), styles, box_w)

    return [
        top,
        Spacer(1, 4),
        employer,
        Spacer(1, 6),
        Paragraph("Employee / Employé(e)", styles["section"]),
        Spacer(1, 2),
        facsimile.box_grid([sin_box], columns=2, col_width=two_col),
        Spacer(1, 2),
        employee,
    ]


def _employment_band(roe: RoeData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the employment-dates + block-15A/15B band (blocks 10-14, 15A, 15B)."""
    two_col = _CONTENT_WIDTH / 2
    box_w = two_col - 6

    dates = facsimile.box_grid(
        [
            _box(layout.BLOCK_10_FIRST_DAY, _date(roe.first_day_worked), styles, box_w),
            _box(layout.BLOCK_11_LAST_DAY_PAID, _date(roe.last_day_paid), styles, box_w),
            _box(layout.BLOCK_12_FINAL_PERIOD_END, _date(roe.final_pay_period_end), styles, box_w),
            _box(layout.BLOCK_13_OCCUPATION, roe.occupation or "", styles, box_w),
            _box(layout.BLOCK_14_EXPECTED_RECALL, _date(roe.expected_recall_date), styles, box_w),
        ],
        columns=2,
        col_width=two_col,
    )
    totals = facsimile.box_grid(
        [
            _box(
                layout.BLOCK_15A_TOTAL_HOURS,
                _hours(roe.total_insurable_hours),
                styles,
                box_w,
                align_left=False,
            ),
            _box(
                layout.BLOCK_15B_TOTAL_EARNINGS,
                money(roe.total_insurable_earnings),
                styles,
                box_w,
                align_left=False,
            ),
        ],
        columns=2,
        col_width=two_col,
    )
    return [
        Paragraph("Employment period / Période d'emploi", styles["section"]),
        Spacer(1, 2),
        dates,
        Spacer(1, 4),
        totals,
    ]


def _pay_period_table(roe: RoeData, styles: dict[str, ParagraphStyle]) -> Table:
    """Build the block-15C insurable-earnings-by-pay-period grid (facsimile styling)."""
    header = [
        Paragraph(f"{en}<br/><font color='#555555'>{fr}</font>", styles["caption"])
        for en, fr in layout.PAY_PERIOD_COLUMNS
    ]
    rows: list[list[object]] = [header]
    for period in roe.pay_periods:
        rows.append(
            [
                Paragraph(str(period.period_number), styles["value_left"]),
                Paragraph(_date(period.period_end), styles["value_left"]),
                Paragraph(money(period.insurable_earnings), styles["value"]),
                Paragraph(_hours(period.insurable_hours), styles["value"]),
            ]
        )
    table = Table(
        rows,
        colWidths=[0.9 * inch, 1.7 * inch, 2.2 * inch, 2.0 * inch],
        repeatRows=1,
    )
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("BACKGROUND", (0, 0), (-1, 0), _TAB_BG),
                ("BOX", (0, 0), (-1, -1), 0.75, _RULE),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, _RULE),
                ("INNERGRID", (0, 1), (-1, -1), 0.25, _GRID),
                ("LINEAFTER", (0, 0), (-2, -1), 0.25, _GRID),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _reason_band(roe: RoeData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the reason / separation-monies / comments band (blocks 16-18)."""
    two_col = _CONTENT_WIDTH / 2
    three_col = _CONTENT_WIDTH / 3
    box_w = three_col - 6

    reason = _box(layout.BLOCK_16_REASON, _reason_text(roe), styles, _CONTENT_WIDTH)
    monies = facsimile.box_grid(
        [
            _box(
                layout.BLOCK_17A_VACATION_PAY,
                _optional_money(roe.vacation_pay),
                styles,
                box_w,
                align_left=False,
            ),
            _box(
                layout.BLOCK_17B_STAT_HOLIDAY_PAY,
                _optional_money(roe.stat_holiday_pay),
                styles,
                box_w,
                align_left=False,
            ),
            _box(
                layout.BLOCK_17C_OTHER_MONIES,
                _optional_money(roe.other_monies),
                styles,
                box_w,
                align_left=False,
            ),
        ],
        columns=3,
        col_width=three_col,
    )
    comment = _box(layout.BLOCK_18_COMMENTS, roe.comment or "", styles, _CONTENT_WIDTH)
    return [
        Paragraph("Reason and separation payments / Raison et sommes versées", styles["section"]),
        Spacer(1, 2),
        facsimile.box_grid([reason], columns=1, col_width=two_col * 2),
        Spacer(1, 2),
        monies,
        Spacer(1, 2),
        facsimile.box_grid([comment], columns=1, col_width=two_col * 2),
    ]


def _certification_band(roe: RoeData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the issuer-certification band (blocks 20-22)."""
    three_col = _CONTENT_WIDTH / 3
    box_w = three_col - 6
    grid = facsimile.box_grid(
        [
            _box(layout.BLOCK_20_LANGUAGE, roe.language, styles, box_w),
            _box(layout.BLOCK_21_ISSUER_PHONE, roe.issuer_phone or "", styles, box_w),
            _box(layout.BLOCK_22_ISSUER_NAME, roe.issuer_name or "", styles, box_w),
        ],
        columns=3,
        col_width=three_col,
    )
    return [
        Paragraph("Certification / Attestation", styles["section"]),
        Spacer(1, 2),
        grid,
    ]


def _roe_flowables(roe: RoeData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the ordered flowables for one ROE facsimile page."""
    story: list[object] = [
        Paragraph("Protected B when completed / Protégé B une fois rempli", styles["protected"]),
        facsimile.title_banner(
            "Service Canada",
            "Record of Employment",
            "Relevé d'emploi",
            None,
            styles,
            width=_CONTENT_WIDTH,
        ),
        Spacer(1, 6),
    ]
    story.extend(_identity_band(roe, styles))
    story.append(Spacer(1, 6))
    story.extend(_employment_band(roe, styles))
    story.append(Spacer(1, 6))
    story.append(
        Paragraph(
            f"Block {layout.BLOCK_15C_EARNINGS_BY_PERIOD.number} — "
            f"{layout.BLOCK_15C_EARNINGS_BY_PERIOD.label_en} / "
            f"{layout.BLOCK_15C_EARNINGS_BY_PERIOD.label_fr}",
            styles["section"],
        )
    )
    story.append(Spacer(1, 2))
    story.append(_pay_period_table(roe, styles))
    story.append(Spacer(1, 6))
    story.extend(_reason_band(roe, styles))
    story.append(Spacer(1, 6))
    story.extend(_certification_band(roe, styles))
    story.append(Spacer(1, 8))
    story.append(
        Paragraph(
            "Facsimile Record of Employment generated by Payette. The legal filing is "
            "the Service Canada ROE Web / bulk-payroll-extract XML — Payette submits "
            "nothing; the operator keys or uploads the ROE and verifies every value "
            "against Service Canada's requirements before filing. A dash in block 15C "
            "marks a period with no recorded hours (e.g. salaried), which must be "
            "supplied before filing. Amounts are in Canadian dollars.",
            styles["note"],
        )
    )
    return story


def render_roe_sheet(roe: RoeData, out_path: Path | str) -> Path:
    """Render a Record of Employment facsimile to a PDF.

    Draws a faithful facsimile of Service Canada's ROE form — numbered blocks in
    the prescribed reading order plus the block-15C per-pay-period grid — from the
    validated ``roe`` values; nothing is recomputed. This is the
    reference/human copy: the legal filing remains the ROE Web / bulk XML.

    Args:
        roe: The assembled, validated ROE.
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.
    """
    target = Path(out_path)
    styles = facsimile.form_styles()
    doc = SimpleDocTemplate(
        str(target),
        pagesize=letter,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
        leftMargin=_MARGIN,
        rightMargin=_MARGIN,
        title=f"ROE — {roe.employee_first_name} {roe.employee_last_name}",
    )
    doc.build(_roe_flowables(roe, styles))
    return target
