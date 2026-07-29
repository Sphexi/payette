# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""T4A slip and T4A Summary PDF rendering.

Renders human-readable year-end documents for the **T4A** (*Statement of Pension,
Retirement, Annuity, and Other Income*): a facsimile slip per recipient and a T4A
Summary. Parallel to the T4 PDF path (:mod:`payette.output.t4`) but for T4A
recipients (pensioners / self-employed payees), whose identity is stored inline.
These PDFs are the operator's/recipient's paper copies; the machine-readable
filing is the CRA XML (:mod:`payette.output.t4a_xml`). The app never submits — the
operator files the XML and hands out these slips.

Rendering is **pure**: the functions take validated value
objects and write a PDF; they read no database and touch no Qt widgets. All
monetary values are :class:`~decimal.Decimal`. A T4A legitimately shows
the recipient's SIN (box 012) — one of the artifacts it belongs on.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# ``money`` is the app-wide canonical formatter. The T4A keeps a plain
# two-column box grid (T4A is not a form-fidelity target); its two small layout
# helpers, previously shared with the T4 slip, are kept local here now that the
# T4 slip re-typeset to the official facsimile.
from payette.formatting import money

_BASE_FONT = "Helvetica"
_BOLD_FONT = "Helvetica-Bold"


def identity_block(lines: list[str], style: ParagraphStyle) -> Paragraph:
    """Render a name/address block as a single multi-line paragraph."""
    text = "<br/>".join(line for line in lines if line)
    return Paragraph(text or "&nbsp;", style)


def box_grid(rows: list[tuple[str, str, Decimal]], styles: dict[str, ParagraphStyle]) -> Table:
    """Build a two-column grid of numbered T4A boxes (box label / amount)."""
    body = styles["body"]

    def cell(box: str, label: str, amount: Decimal) -> Table:
        inner = [
            [Paragraph(f"<b>Box {box}</b> — {label}", body)],
            [Paragraph(money(amount), body)],
        ]
        table = Table(inner, colWidths=[3.2 * inch])
        table.setStyle(
            TableStyle(
                [
                    ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
                    ("LINEBELOW", (0, 0), (-1, 0), 0.3, colors.HexColor("#cccccc")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f5f5f5")),
                    ("ALIGN", (0, 1), (0, 1), "RIGHT"),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ]
            )
        )
        return table

    grid_rows: list[list[Table | str]] = []
    pending: list[Table] = []
    for box, label, amount in rows:
        pending.append(cell(box, label, amount))
        if len(pending) == 2:
            grid_rows.append([pending[0], pending[1]])
            pending = []
    if pending:
        grid_rows.append([pending[0], ""])

    grid = Table(grid_rows, colWidths=[3.4 * inch, 3.4 * inch], hAlign="LEFT")
    grid.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    return grid


_BASE_FONT = "Helvetica"
_BOLD_FONT = "Helvetica-Bold"


class T4ASlipData(BaseModel):
    """Everything needed to render one recipient's T4A slip.

    Frozen; box amounts are :class:`~decimal.Decimal`.

    Attributes:
        tax_year: The calendar tax year the slip covers.
        payer_name: The payer's operating or legal name.
        payer_account: The payer's CRA payroll account (BN/RP), if set.
        payer_address_lines: Payer address lines (already formatted).
        recipient_name: The recipient's display name (individual or business).
        recipient_identifier_label: ``"SIN (box 012)"`` or ``"Business number"``.
        recipient_identifier: The formatted SIN or BN string shown on the slip.
        recipient_address_lines: Recipient address lines (already formatted).
        report_type_label: Human label for the report type (original/amended/…).
        box_016_pension .. box_048_fees_for_services: The six T4A amounts.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    payer_name: str
    payer_account: str | None = None
    payer_address_lines: list[str] = []

    recipient_name: str
    recipient_identifier_label: str
    recipient_identifier: str
    recipient_address_lines: list[str] = []
    report_type_label: str = "O — original"

    box_016_pension: Decimal = Decimal("0")
    box_018_lump_sum: Decimal = Decimal("0")
    box_020_self_employed_commissions: Decimal = Decimal("0")
    box_022_income_tax: Decimal = Decimal("0")
    box_024_annuities: Decimal = Decimal("0")
    box_048_fees_for_services: Decimal = Decimal("0")


class T4ASummaryData(BaseModel):
    """Everything needed to render the T4A Summary for one tax year.

    Frozen; all money is :class:`~decimal.Decimal`.

    Attributes:
        tax_year: The calendar tax year.
        payer_name: The payer's operating or legal name.
        payer_account: The payer's CRA payroll account (BN/RP), if set.
        payer_address_lines: Payer address lines (already formatted).
        slip_count: Number of T4A slips filed.
        total_pension .. total_fees_for_services: The T4A total boxes.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    payer_name: str
    payer_account: str | None = None
    payer_address_lines: list[str] = []

    slip_count: int = 0
    total_pension: Decimal = Decimal("0")
    total_lump_sum: Decimal = Decimal("0")
    total_self_employed_commissions: Decimal = Decimal("0")
    total_annuities: Decimal = Decimal("0")
    total_income_tax: Decimal = Decimal("0")
    total_fees_for_services: Decimal = Decimal("0")


def _styles() -> dict[str, ParagraphStyle]:
    """Return the small set of paragraph styles used across the T4A documents."""
    sheet = getSampleStyleSheet()
    title = ParagraphStyle(
        "T4ATitle", parent=sheet["Title"], fontName=_BOLD_FONT, fontSize=15, spaceAfter=2
    )
    heading = ParagraphStyle(
        "T4AHeading",
        parent=sheet["Normal"],
        fontName=_BOLD_FONT,
        fontSize=9,
        textColor=colors.HexColor("#444444"),
        spaceAfter=2,
    )
    body = ParagraphStyle(
        "T4ABody", parent=sheet["Normal"], fontName=_BASE_FONT, fontSize=9, leading=12
    )
    note = ParagraphStyle(
        "T4ANote",
        parent=sheet["Normal"],
        fontName=_BASE_FONT,
        fontSize=7,
        textColor=colors.HexColor("#777777"),
        leading=9,
    )
    return {"title": title, "heading": heading, "body": body, "note": note}


def _t4a_slip_flowables(data: T4ASlipData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the ordered flowables for one T4A slip page (the base template)."""
    story: list[object] = []
    story.append(
        Paragraph(
            f"T4A — Statement of Pension, Retirement, Annuity, and Other Income — {data.tax_year}",
            styles["title"],
        )
    )
    story.append(Spacer(1, 6))

    payer_lines = [f"<b>{data.payer_name}</b>"]
    if data.payer_account:
        payer_lines.append(f"Payroll account: {data.payer_account}")
    payer_lines.extend(data.payer_address_lines)

    recipient_lines = [
        f"<b>{data.recipient_name}</b>",
        f"{data.recipient_identifier_label}: {data.recipient_identifier}",
        f"Report type: {data.report_type_label}",
    ]
    recipient_lines.extend(data.recipient_address_lines)

    header = Table(
        [
            [
                identity_block(["<b>Payer</b>", *payer_lines], styles["body"]),
                identity_block(["<b>Recipient</b>", *recipient_lines], styles["body"]),
            ]
        ],
        colWidths=[3.4 * inch, 3.4 * inch],
        hAlign="LEFT",
    )
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(header)
    story.append(Spacer(1, 12))

    box_rows: list[tuple[str, str, Decimal]] = [
        ("016", "Pension or superannuation", data.box_016_pension),
        ("022", "Income tax deducted", data.box_022_income_tax),
        ("018", "Lump-sum payments", data.box_018_lump_sum),
        ("020", "Self-employed commissions", data.box_020_self_employed_commissions),
        ("024", "Annuities", data.box_024_annuities),
        ("048", "Fees for services", data.box_048_fees_for_services),
    ]
    story.append(box_grid(box_rows, styles))
    story.append(Spacer(1, 10))
    story.append(
        Paragraph(
            "Facsimile T4A slip generated by Payette. File the CRA XML return "
            "electronically; provide this copy to the recipient. Amounts are in "
            "Canadian dollars. Fees for services (box 048) are reported before GST/HST.",
            styles["note"],
        )
    )
    return story


def render_t4a_slips(slips: list[T4ASlipData], out_path: Path | str) -> Path:
    """Render a tax year's T4A slips to one PDF, one page per recipient.

    Args:
        slips: The per-recipient slip data, in the order pages appear.
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.

    Raises:
        ValueError: If ``slips`` is empty (nothing to render).
    """
    if not slips:
        raise ValueError("No T4A slips to render")

    target = Path(out_path)
    styles = _styles()
    doc = SimpleDocTemplate(
        str(target),
        pagesize=letter,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        leftMargin=0.7 * inch,
        rightMargin=0.7 * inch,
        title=f"T4A Slips {slips[0].tax_year}",
    )
    story: list[object] = []
    for index, data in enumerate(slips):
        story.extend(_t4a_slip_flowables(data, styles))
        if index < len(slips) - 1:
            story.append(PageBreak())
    doc.build(story)
    return target


def render_t4a_summary(summary: T4ASummaryData, out_path: Path | str) -> Path:
    """Render the T4A Summary for a tax year to a one-page PDF."""
    target = Path(out_path)
    styles = _styles()
    doc = SimpleDocTemplate(
        str(target),
        pagesize=letter,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        leftMargin=0.7 * inch,
        rightMargin=0.7 * inch,
        title=f"T4A Summary {summary.tax_year}",
    )

    story: list[object] = []
    story.append(Paragraph(f"T4A Summary — {summary.tax_year}", styles["title"]))
    story.append(Paragraph(summary.payer_name, styles["heading"]))
    account_lines = []
    if summary.payer_account:
        account_lines.append(f"Payroll account: {summary.payer_account}")
    account_lines.extend(summary.payer_address_lines)
    if account_lines:
        story.append(identity_block(account_lines, styles["body"]))
    story.append(Paragraph(f"Number of T4A slips filed: {summary.slip_count}", styles["body"]))
    story.append(Spacer(1, 12))

    rows: list[list[str]] = [["Box", "Description", "Amount"]]
    for box, label, amount in (
        ("016", "Pension or superannuation", summary.total_pension),
        ("018", "Lump-sum payments", summary.total_lump_sum),
        ("020", "Self-employed commissions", summary.total_self_employed_commissions),
        ("024", "Annuities", summary.total_annuities),
        ("022", "Income tax deducted", summary.total_income_tax),
        ("048", "Fees for services", summary.total_fees_for_services),
    ):
        rows.append([box, label, money(amount)])

    table = Table(rows, colWidths=[0.7 * inch, 4.3 * inch, 1.6 * inch], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("FONT", (0, 0), (-1, 0), _BOLD_FONT, 9),
                ("FONT", (0, 1), (-1, -1), _BASE_FONT, 9),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f0f0")),
                ("ALIGN", (2, 0), (2, -1), "RIGHT"),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.HexColor("#999999")),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(table)
    story.append(Spacer(1, 14))
    story.append(
        Paragraph(
            "Generated by Payette. Upload the CRA T4A XML yourself via Internet File "
            "Transfer — Payette never submits.",
            styles["note"],
        )
    )
    doc.build(story)
    return target
