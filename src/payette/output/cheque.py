# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Cheque register and optional printable cheque PDF.

For cheque-method employees, a pay run produces a **cheque register** — a report
listing, per employee, the cheque number, date, payee, net amount, and the
amount spelled in words (:mod:`payette.output.amount_words`), plus a register
total. Cheque numbers are drawn from the running ``app_settings.next_cheque_number``
sequence; the assignment and the sequence advance are owned by
:mod:`payette.services.output_service` (this module only renders what it is
given). An optional printable cheque PDF (:func:`render_cheques`) lays one cheque
per page at configurable positions — there is no bank integration; the
operator prints and signs the cheques themselves.

Rendering is **pure**: the functions take validated
data and write a PDF; they read no database. All money is
:class:`~decimal.Decimal`. Amounts are formatted with the reportlab
base-14 ``Helvetica`` family (no external fonts bundled).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from payette.formatting import money
from payette.output.amount_words import amount_to_words

_BASE_FONT = "Helvetica"
_BOLD_FONT = "Helvetica-Bold"


class ChequeEntry(BaseModel):
    """One employee's cheque within a run's register.

    Frozen. The amount is the employee's net pay for the run; the cheque number
    is assigned from the running sequence by the output service. The words form
    of the amount is derived on render (:func:`~payette.output.amount_words.amount_to_words`).

    Attributes:
        cheque_number: The sequential cheque number assigned to this payee.
        payee: The employee's full name (the cheque payee).
        amount: The cheque amount (the employee's net pay for the run).
        employee_number: The operator-assigned employee number (for reference).
    """

    model_config = ConfigDict(frozen=True)

    cheque_number: int
    payee: str
    amount: Decimal
    employee_number: str = ""


class ChequeRegisterData(BaseModel):
    """A run's cheque register: the employer, the date, and the cheque entries.

    Frozen. The register total is derived (:attr:`total`) rather than stored, so
    it always reconciles with the entries.

    Attributes:
        employer_name: The employer's operating or legal name.
        pay_date: The date on the cheques (the run's pay date).
        entries: The per-employee cheque entries, in cheque-number order.
    """

    model_config = ConfigDict(frozen=True)

    employer_name: str
    pay_date: date
    entries: list[ChequeEntry]

    @property
    def total(self) -> Decimal:
        """The sum of all cheque amounts in the register (Decimal)."""
        total = Decimal("0")
        for entry in self.entries:
            total += entry.amount
        return total


class ChequeLayout(BaseModel):
    """Positions (in inches from the page's bottom-left) for a printable cheque.

    Defaults place the cheque in the top third of a US-Letter page — a common
    layout for a cheque-on-top stock. Positions are configurable so the operator
    can match their pre-printed cheque stock; there is no bank integration.
    Frozen.

    Attributes:
        date_xy: (x, y) of the date field.
        payee_xy: (x, y) of the payee name field.
        amount_numeric_xy: (x, y) of the numeric amount box.
        amount_words_xy: (x, y) of the amount-in-words (courtesy) line.
        memo_xy: (x, y) of the memo field.
    """

    model_config = ConfigDict(frozen=True)

    date_xy: tuple[float, float] = (6.2, 9.6)
    payee_xy: tuple[float, float] = (1.2, 9.0)
    amount_numeric_xy: tuple[float, float] = (6.5, 9.0)
    amount_words_xy: tuple[float, float] = (1.2, 8.6)
    memo_xy: tuple[float, float] = (1.2, 7.9)


def render_cheque_register(data: ChequeRegisterData, out_path: Path | str) -> Path:
    """Render a run's cheque register to a PDF report.

    The report lists each cheque (number, date, payee, amount, amount in words)
    and a bold total row.

    Args:
        data: The register to render.
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.

    Raises:
        ValueError: If the register has no entries.
    """
    if not data.entries:
        raise ValueError("No cheque entries to render")

    target = Path(out_path)
    sheet = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "RegisterTitle", parent=sheet["Title"], fontName=_BOLD_FONT, fontSize=15
    )
    heading_style = ParagraphStyle(
        "RegisterHeading", parent=sheet["Normal"], fontName=_BOLD_FONT, fontSize=9
    )
    cell_style = ParagraphStyle(
        "RegisterCell", parent=sheet["Normal"], fontName=_BASE_FONT, fontSize=8, leading=10
    )

    story: list[object] = [
        Paragraph("Cheque Register", title_style),
        Paragraph(data.employer_name, heading_style),
        Paragraph(f"Pay date: {data.pay_date.isoformat()}", cell_style),
        Spacer(1, 12),
    ]

    header: list[object] = ["Cheque #", "Date", "Payee", "Amount", "Amount in words"]
    rows: list[list[object]] = [header]
    for entry in data.entries:
        rows.append(
            [
                str(entry.cheque_number),
                data.pay_date.isoformat(),
                Paragraph(entry.payee, cell_style),
                money(entry.amount),
                Paragraph(amount_to_words(entry.amount), cell_style),
            ]
        )
    total_row_index = len(rows)
    rows.append(["", "", "Total", money(data.total), ""])

    table = Table(
        rows,
        colWidths=[0.8 * inch, 0.9 * inch, 1.8 * inch, 1.0 * inch, 2.6 * inch],
        hAlign="LEFT",
    )
    table.setStyle(
        TableStyle(
            [
                ("FONT", (0, 0), (-1, 0), _BOLD_FONT, 9),
                ("FONT", (0, 1), (-1, -1), _BASE_FONT, 8),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f0f0")),
                ("ALIGN", (0, 0), (0, -1), "CENTER"),
                ("ALIGN", (3, 0), (3, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.HexColor("#999999")),
                ("LINEABOVE", (0, total_row_index), (-1, total_row_index), 0.5, colors.grey),
                ("FONT", (0, total_row_index), (-1, total_row_index), _BOLD_FONT, 9),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(table)

    doc = SimpleDocTemplate(
        str(target),
        pagesize=letter,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        leftMargin=0.7 * inch,
        rightMargin=0.7 * inch,
        title="Cheque Register",
    )
    doc.build(story)
    return target


def render_cheques(
    data: ChequeRegisterData,
    out_path: Path | str,
    *,
    layout: ChequeLayout | None = None,
) -> Path:
    """Render one printable cheque per page at configurable positions.

    Optional companion to the register: each entry is drawn on its own page with
    the date, payee, numeric amount, and amount-in-words placed per ``layout``.
    No bank integration — the operator prints and signs.

    Args:
        data: The register whose entries become cheques.
        out_path: Destination PDF path (parent directory must exist).
        layout: Field positions; defaults to :class:`ChequeLayout` defaults.

    Returns:
        The written PDF path.

    Raises:
        ValueError: If the register has no entries.
    """
    if not data.entries:
        raise ValueError("No cheques to render")

    target = Path(out_path)
    pos = layout or ChequeLayout()
    canvas = Canvas(str(target), pagesize=letter)
    for entry in data.entries:
        canvas.setFont(_BASE_FONT, 10)
        canvas.drawString(pos.date_xy[0] * inch, pos.date_xy[1] * inch, data.pay_date.isoformat())
        canvas.drawString(pos.payee_xy[0] * inch, pos.payee_xy[1] * inch, entry.payee)
        canvas.drawRightString(
            pos.amount_numeric_xy[0] * inch,
            pos.amount_numeric_xy[1] * inch,
            f"**{money(entry.amount)}",
        )
        canvas.drawString(
            pos.amount_words_xy[0] * inch,
            pos.amount_words_xy[1] * inch,
            amount_to_words(entry.amount),
        )
        canvas.setFont(_BASE_FONT, 8)
        canvas.drawString(
            pos.memo_xy[0] * inch,
            pos.memo_xy[1] * inch,
            f"Payroll — cheque #{entry.cheque_number}",
        )
        canvas.showPage()
    canvas.save()
    return target
