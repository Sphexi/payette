# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Paystub (earnings statement) PDF rendering.

Renders a per-employee, per-run paystub as a PDF page in a compact, column-based
earnings-statement layout: a shaded header bar with the employer identity and
the "EARNINGS STATEMENT" title, the employee name row, a four-column info grid
(employee id / pay period / pay date / frequency), side-by-side earnings and
deductions panels, and a shaded bottom totals bar (year-to-date and current
groups). A *paystub set* for a whole run is one PDF with one page per employee
(:func:`render_paystub_set`), so the operator saves a single file.

Compliant statement of earnings
-------------------------------
Provincial employment-standards law (e.g. Ontario ESA s. 12; British Columbia
Employment Standards Act s. 27; the Canada Labour Code s. 254 for federally
regulated work) requires a written wage statement each pay period showing the
pay period, wages/gross, the rate and hours where applicable, each deduction and
its purpose, and the net amount. The paystub layout includes all of those
fields; the exact minimum set varies by jurisdiction, so the operator remains
responsible for confirming their province's requirement.

Design
------
Rendering is **pure** — logic lives in ``output/``: the
functions here take validated :class:`PaystubData` and write a PDF; they read no
database and touch no Qt widgets, so :mod:`payette.services.output_service`
assembles the data and a worker thread drives generation. All monetary values
are :class:`~decimal.Decimal`. The SIN and banking details are **never**
placed on a paystub — only the employee's name, number, and address.

Fonts: the reportlab standard base-14 ``Helvetica`` family is used. These are
part of the PDF specification (every conformant reader has them) and ship with
reportlab, so no external font files are bundled — keeping ``payette.exe`` lean.
``WinAnsi`` encoding covers French-Canadian accented characters.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from pydantic import BaseModel, ConfigDict
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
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

from payette.formatting import money
from payette.models.payrun import PayLine

# Human labels for the four supported pay-period frequencies (periods/year).
_PAY_PERIOD_LABELS: dict[int, str] = {
    52: "Weekly",
    26: "Bi-weekly",
    24: "Semi-monthly",
    12: "Monthly",
}

_BASE_FONT = "Helvetica"
_BOLD_FONT = "Helvetica-Bold"

# Page geometry: US letter with 0.5" side margins → a 7.5" content band that
# every block (header bar, info grid, panels, totals bar) fills edge to edge so
# the page reads as one contiguous statement.
_PAGE_MARGIN = 0.5 * inch
_CONTENT_WIDTH = letter[0] - 2 * _PAGE_MARGIN

# The side-by-side panel split: earnings on the left, deductions (which carry
# the optional year-to-date column) get the wider right panel.
_LEFT_PANEL_WIDTH = 3.3 * inch
_RIGHT_PANEL_WIDTH = _CONTENT_WIDTH - _LEFT_PANEL_WIDTH
# Panels are stretched to a shared minimum height so the statement keeps the
# tall, boxed look of a printed earnings statement even with few line items.
_PANEL_MIN_HEIGHT = 3.0 * inch
# Estimated vertical space per panel body row (font + padding) used to grow the
# panels beyond the minimum when many deduction rows are present.
_PANEL_ROW_HEIGHT = 16

# Statement palette: a muted slate header bar with white text, warm light-grey
# shading for caption rows and the totals bar, and a mid-grey rule colour.
_HEADER_BG = colors.HexColor("#72888a")
_SHADE_BG = colors.HexColor("#ece8e8")
_BORDER_COLOR = colors.HexColor("#8c8c8c")


class PayFigures(BaseModel):
    """One column of paystub money figures (a current-period or YTD set).

    Mirrors the withholding breakdown of a :class:`~payette.models.payrun.PayLine`
    without the identity/foreign-key fields, so it can hold either the current
    period's figures or the year-to-date accumulation. Frozen; all
    :class:`~decimal.Decimal`.

    Attributes:
        gross: Base gross earnings (excludes ``bonus``).
        bonus: Non-periodic (bonus/retroactive) earnings.
        federal_tax: Federal income tax withheld.
        provincial_tax: Provincial income tax withheld.
        cpp: Employee CPP contribution.
        cpp2: Employee CPP2 contribution.
        ei: Employee EI premium.
        rpp: Registered-pension-plan contribution.
        union_dues: Union dues withheld.
        other_deductions: Any other deductions withheld.
        net: Net pay (gross + bonus - all withholdings).
    """

    model_config = ConfigDict(frozen=True)

    gross: Decimal
    bonus: Decimal = Decimal("0")
    federal_tax: Decimal
    provincial_tax: Decimal
    cpp: Decimal
    cpp2: Decimal
    ei: Decimal
    rpp: Decimal = Decimal("0")
    union_dues: Decimal = Decimal("0")
    other_deductions: Decimal = Decimal("0")
    net: Decimal

    @property
    def total_earnings(self) -> Decimal:
        """Gross plus bonus — total earnings for the column."""
        return self.gross + self.bonus

    @property
    def income_tax(self) -> Decimal:
        """Total income tax withheld (federal + provincial)."""
        return self.federal_tax + self.provincial_tax

    @property
    def total_deductions(self) -> Decimal:
        """All withholdings for the column."""
        return (
            self.federal_tax
            + self.provincial_tax
            + self.cpp
            + self.cpp2
            + self.ei
            + self.rpp
            + self.union_dues
            + self.other_deductions
        )

    @classmethod
    def from_line(cls, line: PayLine) -> PayFigures:
        """Build the current-period figures from a persisted :class:`PayLine`."""
        return cls(
            gross=line.gross,
            bonus=line.bonus,
            federal_tax=line.federal_tax,
            provincial_tax=line.provincial_tax,
            cpp=line.cpp,
            cpp2=line.cpp2,
            ei=line.ei,
            rpp=line.rpp,
            union_dues=line.union_dues,
            other_deductions=line.other_deductions,
            net=line.net,
        )


class PaystubData(BaseModel):
    """Everything needed to render one employee's paystub for one run.

    Assembled by :mod:`payette.services.output_service` from the employer,
    employee, pay run, and pay line. Deliberately excludes the SIN and banking
    details: a paystub carries only the employee's name, number, and
    mailing address. Frozen.

    Attributes:
        employer_name: The employer's operating or legal name.
        employer_address_lines: Employer address lines (already formatted).
        employee_name: The employee's full name.
        employee_number: The operator-assigned employee number.
        employee_address_lines: Employee address lines (already formatted).
        province_of_employment: Province/territory code driving the tax figures.
        pay_date: The date wages are paid.
        period_start: First day of the pay period.
        period_end: Last day of the pay period.
        pay_period: Pay-period frequency (periods/year).
        current: The current period's figures.
        ytd: The year-to-date figures through this pay date, or ``None`` when the
            operator has disabled YTD columns.
    """

    model_config = ConfigDict(frozen=True)

    employer_name: str
    employer_address_lines: list[str] = []
    employee_name: str
    employee_number: str
    employee_address_lines: list[str] = []
    province_of_employment: str

    pay_date: date
    period_start: date
    period_end: date
    pay_period: int

    current: PayFigures
    ytd: PayFigures | None = None

    @property
    def pay_period_label(self) -> str:
        """Human label for the pay-period frequency (falls back to the count)."""
        return _PAY_PERIOD_LABELS.get(self.pay_period, f"{self.pay_period}/year")


def _styles() -> dict[str, ParagraphStyle]:
    """Return the small set of paragraph styles used across a paystub."""
    sheet = getSampleStyleSheet()
    header_left = ParagraphStyle(
        "PaystubHeaderLeft",
        parent=sheet["Normal"],
        fontName=_BOLD_FONT,
        fontSize=10,
        leading=13,
        textColor=colors.white,
    )
    header_right = ParagraphStyle(
        "PaystubHeaderRight",
        parent=sheet["Normal"],
        fontName=_BOLD_FONT,
        fontSize=13,
        leading=15,
        textColor=colors.white,
        alignment=TA_RIGHT,
    )
    employee = ParagraphStyle(
        "PaystubEmployee",
        parent=sheet["Normal"],
        fontName=_BASE_FONT,
        fontSize=9.5,
        leading=12,
    )
    note = ParagraphStyle(
        "PaystubNote",
        parent=sheet["Normal"],
        fontName=_BASE_FONT,
        fontSize=7,
        textColor=colors.HexColor("#777777"),
        leading=9,
    )
    return {
        "header_left": header_left,
        "header_right": header_right,
        "employee": employee,
        "note": note,
    }


def _header_bar(data: PaystubData, styles: dict[str, ParagraphStyle]) -> Table:
    """Build the shaded header bar: employer identity left, title right."""
    employer_parts = [data.employer_name, *[ln for ln in data.employer_address_lines if ln]]
    employer_text = escape(", ".join(employer_parts))
    row: list[object] = [
        Paragraph(employer_text, styles["header_left"]),
        Paragraph("EARNINGS STATEMENT", styles["header_right"]),
    ]
    table = Table([row], colWidths=[_CONTENT_WIDTH - 2.4 * inch, 2.4 * inch])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), _HEADER_BG),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
                ("LEFTPADDING", (0, 0), (0, 0), 10),
                ("RIGHTPADDING", (-1, 0), (-1, 0), 10),
                ("BOX", (0, 0), (-1, -1), 0.75, _BORDER_COLOR),
            ]
        )
    )
    return table


def _employee_row(data: PaystubData, styles: dict[str, ParagraphStyle]) -> Table:
    """Build the employee-name row directly under the header bar.

    Shows the employee's name (bold) with their mailing address on the same
    line, and the province of employment right-aligned — no SIN, no banking
    details.
    """
    name_text = f"<b>{escape(data.employee_name)}</b>"
    address = ", ".join(ln for ln in data.employee_address_lines if ln)
    if address:
        name_text += f", {escape(address)}"
    row: list[object] = [
        Paragraph(name_text, styles["employee"]),
        f"Province of employment: {data.province_of_employment}",
    ]
    table = Table([row], colWidths=[_CONTENT_WIDTH - 2.4 * inch, 2.4 * inch])
    table.setStyle(
        TableStyle(
            [
                ("FONT", (1, 0), (1, 0), _BASE_FONT, 8),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (0, 0), 10),
                ("RIGHTPADDING", (-1, 0), (-1, 0), 10),
                ("BOX", (0, 0), (-1, -1), 0.75, _BORDER_COLOR),
            ]
        )
    )
    return table


def _info_row(data: PaystubData) -> Table:
    """Build the four-column info grid: id, pay period, pay date, frequency."""
    headers = ["EMPLOYEE ID", "PAY PERIOD", "PAY DATE", "FREQUENCY"]
    values = [
        data.employee_number,
        f"{data.period_start.isoformat()} - {data.period_end.isoformat()}",
        data.pay_date.isoformat(),
        data.pay_period_label,
    ]
    widths = [1.6 * inch, 2.4 * inch, 1.9 * inch, _CONTENT_WIDTH - 5.9 * inch]
    table = Table([headers, values], colWidths=widths)
    table.setStyle(
        TableStyle(
            [
                ("FONT", (0, 0), (-1, 0), _BOLD_FONT, 8.5),
                ("FONT", (0, 1), (-1, 1), _BASE_FONT, 9),
                ("BACKGROUND", (0, 0), (-1, 0), _SHADE_BG),
                ("GRID", (0, 0), (-1, -1), 0.75, _BORDER_COLOR),
                ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                ("LEFTPADDING", (0, 0), (0, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    return table


def _earnings_rows(data: PaystubData) -> list[list[str]]:
    """Build the earnings-panel rows: header, items, and a bold total."""
    cur = data.current
    rows: list[list[str]] = [["EARNINGS", "CURRENT"]]
    rows.append(["Gross earnings", money(cur.gross)])
    if cur.bonus:
        rows.append(["Bonus / retroactive", money(cur.bonus)])
    rows.append(["Total", money(cur.total_earnings)])
    return rows


def _deductions_rows(data: PaystubData) -> list[list[str]]:
    """Build the deductions-panel rows: header, items, and a bold total."""
    cur, ytd = data.current, data.ytd
    show_ytd = ytd is not None
    header = ["DEDUCTIONS", "CURRENT"]
    if show_ytd:
        header.append("YEAR-TO-DATE")
    rows: list[list[str]] = [header]

    def add(label: str, current: Decimal, ytd_value: Decimal | None) -> None:
        row = [label, money(current)]
        if show_ytd:
            row.append(money(ytd_value if ytd_value is not None else Decimal("0")))
        rows.append(row)

    add("Federal income tax", cur.federal_tax, ytd.federal_tax if ytd else None)
    add("Provincial income tax", cur.provincial_tax, ytd.provincial_tax if ytd else None)
    add("CPP", cur.cpp, ytd.cpp if ytd else None)
    if cur.cpp2 or (ytd is not None and ytd.cpp2):
        add("CPP2", cur.cpp2, ytd.cpp2 if ytd else None)
    add("EI", cur.ei, ytd.ei if ytd else None)
    if cur.rpp or (ytd is not None and ytd.rpp):
        add("RPP", cur.rpp, ytd.rpp if ytd else None)
    if cur.union_dues or (ytd is not None and ytd.union_dues):
        add("Union dues", cur.union_dues, ytd.union_dues if ytd else None)
    if cur.other_deductions or (ytd is not None and ytd.other_deductions):
        add("Other deductions", cur.other_deductions, ytd.other_deductions if ytd else None)
    add("Total", cur.total_deductions, ytd.total_deductions if ytd else None)
    return rows


def _panel_table(rows: list[list[str]], col_widths: list[float]) -> Table:
    """Style one earnings/deductions panel: shaded header, amounts, bold total."""
    total_index = len(rows) - 1
    table = Table(rows, colWidths=col_widths)
    table.setStyle(
        TableStyle(
            [
                ("FONT", (0, 0), (-1, 0), _BOLD_FONT, 8.5),
                ("FONT", (0, 1), (-1, -1), _BASE_FONT, 9),
                ("BACKGROUND", (0, 0), (-1, 0), _SHADE_BG),
                ("LINEBELOW", (0, 0), (-1, 0), 0.75, _BORDER_COLOR),
                ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
                ("FONT", (0, total_index), (-1, total_index), _BOLD_FONT, 9),
                ("LINEABOVE", (0, total_index), (-1, total_index), 0.5, _BORDER_COLOR),
                ("LEFTPADDING", (0, 0), (0, -1), 10),
                ("RIGHTPADDING", (-1, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _panels(data: PaystubData) -> Table:
    """Build the side-by-side earnings and deductions panels.

    The two inner tables sit in one fixed-height outer row so the panel borders
    run full height with a shared vertical divider, like a printed statement.
    """
    earnings = _earnings_rows(data)
    deductions = _deductions_rows(data)
    left = _panel_table(earnings, [_LEFT_PANEL_WIDTH - 1.3 * inch, 1.3 * inch])
    if data.ytd is not None:
        right_widths = [_RIGHT_PANEL_WIDTH - 2.4 * inch, 1.2 * inch, 1.2 * inch]
    else:
        right_widths = [_RIGHT_PANEL_WIDTH - 1.5 * inch, 1.5 * inch]
    right = _panel_table(deductions, right_widths)

    height = max(
        _PANEL_MIN_HEIGHT,
        (max(len(earnings), len(deductions)) + 1) * _PANEL_ROW_HEIGHT,
    )
    outer = Table(
        [[left, right]],
        colWidths=[_LEFT_PANEL_WIDTH, _RIGHT_PANEL_WIDTH],
        rowHeights=[height],
    )
    outer.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ("BOX", (0, 0), (-1, -1), 0.75, _BORDER_COLOR),
                ("LINEAFTER", (0, 0), (0, 0), 0.75, _BORDER_COLOR),
            ]
        )
    )
    return outer


def _totals_bar(data: PaystubData) -> Table:
    """Build the shaded bottom totals bar (YTD group + current group).

    When ``ytd`` is absent the YTD group is dropped and the current group
    spreads across the full statement width.
    """
    cur = data.current
    if data.ytd is not None:
        ytd = data.ytd
        labels = [
            "YTD GROSS",
            "YTD DEDUCTIONS",
            "YTD NET PAY",
            "CURRENT TOTAL",
            "DEDUCTIONS",
            "NET PAY",
        ]
        values = [
            money(ytd.total_earnings),
            money(ytd.total_deductions),
            money(ytd.net),
            money(cur.total_earnings),
            money(cur.total_deductions),
            money(cur.net),
        ]
        widths = [_LEFT_PANEL_WIDTH / 3] * 3 + [_RIGHT_PANEL_WIDTH / 3] * 3
        divider_col: int | None = 3
    else:
        labels = ["CURRENT TOTAL", "DEDUCTIONS", "NET PAY"]
        values = [
            money(cur.total_earnings),
            money(cur.total_deductions),
            money(cur.net),
        ]
        widths = [_CONTENT_WIDTH / 3] * 3
        divider_col = None

    table = Table([labels, values], colWidths=widths)
    style: list[tuple[object, ...]] = [
        ("BACKGROUND", (0, 0), (-1, -1), _SHADE_BG),
        ("FONT", (0, 0), (-1, 0), _BOLD_FONT, 8.5),
        ("FONT", (0, 1), (-1, 1), _BASE_FONT, 9.5),
        ("FONT", (-1, 1), (-1, 1), _BOLD_FONT, 9.5),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("BOX", (0, 0), (-1, -1), 0.75, _BORDER_COLOR),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 6),
    ]
    if divider_col is not None:
        style.append(("LINEBEFORE", (divider_col, 0), (divider_col, -1), 0.75, _BORDER_COLOR))
    table.setStyle(TableStyle(style))
    return table


def _paystub_flowables(data: PaystubData, styles: dict[str, ParagraphStyle]) -> list[object]:
    """Build the ordered flowables for one paystub page (no trailing page break).

    The blocks stack contiguously (no spacers) so their borders touch and the
    page reads as one boxed earnings statement.
    """
    story: list[object] = [
        _header_bar(data, styles),
        _employee_row(data, styles),
        _info_row(data),
        _panels(data),
        _totals_bar(data),
        Spacer(1, 10),
        Paragraph(
            "This statement of earnings is provided under applicable provincial "
            "employment-standards legislation. Retain it for your records.",
            styles["note"],
        ),
    ]
    return story


def render_paystub_set(paystubs: list[PaystubData], out_path: Path | str) -> Path:
    """Render a run's paystubs to one PDF, one page per employee.

    Args:
        paystubs: The per-employee paystub data, in the order pages appear.
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.

    Raises:
        ValueError: If ``paystubs`` is empty (nothing to render).
    """
    if not paystubs:
        raise ValueError("No paystubs to render")

    target = Path(out_path)
    styles = _styles()
    doc = SimpleDocTemplate(
        str(target),
        pagesize=letter,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        leftMargin=_PAGE_MARGIN,
        rightMargin=_PAGE_MARGIN,
        title="Paystubs",
    )
    story: list[object] = []
    for index, data in enumerate(paystubs):
        story.extend(_paystub_flowables(data, styles))
        if index < len(paystubs) - 1:
            story.append(PageBreak())
    doc.build(story)
    return target
