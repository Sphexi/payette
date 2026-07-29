# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Report presentation tables and file exporters.

This module is the shared serialization layer for the reports. Every
report is first turned into a single presentation-neutral :class:`ReportTable`
(a title, typed columns, and rows of ``Decimal``/text cells). The UI renders that
table in a ``QTableView`` and the file writers here serialize the *same* table —
so the on-screen view and every exported file are one source of truth and the
serialization code is shared across all reports.

Formats (uniform export picker):

* **CSV** — stdlib ``csv``; money written as a plain ``0.00`` decimal string (no
  thousands separators) so it re-imports cleanly.
* **XLSX** — ``openpyxl``; money written as the real :class:`~decimal.Decimal`
  value with a ``#,##0.00`` number format (no float ever touches the money path)
  so Excel keeps full precision.
* **PDF** — ``reportlab``, reusing the paystub output conventions.
* **IIF** — QuickBooks-Desktop tab-delimited ``!TRNS``/``!SPL``/``!ENDTRNS``
  general-journal file, emitted deterministically from the posting set; applies
  to the journal (C1) and general ledger (C2) only.

Rendering is **pure**: the writers take a :class:`ReportTable` (or, for IIF, a
:class:`~payette.services.reporting.JournalReport`) and write a file. They read
no database and touch no Qt widgets, so a worker thread can drive generation.
All money is :class:`~decimal.Decimal`; a single float here would be a bug.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from payette.formatting import money
from payette.services.remittances import RemittanceSummary
from payette.services.reporting import (
    CostOfLabourReport,
    CostOfLabourRow,
    EmployeeDetailReport,
    GeneralLedgerReport,
    JournalReport,
    PaymentRegisterReport,
    PayrollSummaryReport,
    PayrollSummaryRow,
    RegisterReport,
    RosterRow,
    T4ReconReport,
    TrialBalanceReport,
)

# --------------------------------------------------------------------------- #
# Format identifiers (the uniform export picker's menu).
# --------------------------------------------------------------------------- #
FORMAT_PDF = "pdf"
FORMAT_CSV = "csv"
FORMAT_XLSX = "xlsx"
FORMAT_IIF = "iif"

# PDF/CSV/XLSX apply to every report; IIF is journal/GL only.
TABLE_FORMATS: tuple[str, ...] = (FORMAT_PDF, FORMAT_CSV, FORMAT_XLSX)
JOURNAL_FORMATS: tuple[str, ...] = (FORMAT_PDF, FORMAT_CSV, FORMAT_XLSX, FORMAT_IIF)

# Human labels + default file extensions for each format.
FORMAT_LABELS: dict[str, str] = {
    FORMAT_PDF: "PDF document (*.pdf)",
    FORMAT_CSV: "CSV file (*.csv)",
    FORMAT_XLSX: "Excel workbook (*.xlsx)",
    FORMAT_IIF: "QuickBooks IIF (*.iif)",
}
FORMAT_EXTENSIONS: dict[str, str] = {
    FORMAT_PDF: ".pdf",
    FORMAT_CSV: ".csv",
    FORMAT_XLSX: ".xlsx",
    FORMAT_IIF: ".iif",
}

_BASE_FONT = "Helvetica"
_BOLD_FONT = "Helvetica-Bold"

CellValue = Decimal | str | None


# =========================================================================== #
# Presentation-neutral report table
# =========================================================================== #
@dataclass(frozen=True)
class ReportColumn:
    """One column of a :class:`ReportTable`.

    Attributes:
        header: Column header text.
        is_money: Whether the column holds monetary ``Decimal`` values (drives
            right-alignment, number formatting, and CSV/XLSX handling).
    """

    header: str
    is_money: bool = False


@dataclass(frozen=True)
class ReportRow:
    """One row of a :class:`ReportTable`.

    Attributes:
        cells: One cell per column — a ``Decimal`` for money columns, a string
            for text columns, or ``None`` for an empty cell.
        kind: ``"data"`` (default), ``"group"`` (an account/section header
            spanning the row), ``"subtotal"``, ``"total"``, or ``"balance"``.
            Controls styling only; the values are never recomputed here.
    """

    cells: tuple[CellValue, ...]
    kind: str = "data"


@dataclass(frozen=True)
class ReportTable:
    """A fully-assembled report ready to render on screen or export to a file.

    Attributes:
        title: The report title.
        columns: The typed columns.
        rows: The data/total/group rows, in display order.
        formats: The export formats applicable to this report (the picker greys
            out any format not listed).
        subtitle: Optional secondary line (date range, filters, etc.).
    """

    title: str
    columns: tuple[ReportColumn, ...]
    rows: tuple[ReportRow, ...]
    formats: tuple[str, ...] = TABLE_FORMATS
    subtitle: str | None = None
    # Optional posting source so a journal/GL table can also export to IIF.
    journal: JournalReport | None = field(default=None, compare=False)


# Leading characters that a spreadsheet interprets as the start of a formula.
# A cell beginning with one of these (or with a tab/CR/newline that shifts the
# value into a formula context) auto-evaluates when the file is opened in
# Excel/LibreOffice — a CSV/formula-injection vector for exfiltration or command
# execution on the recipient's machine.
_FORMULA_TRIGGERS: frozenset[str] = frozenset("=+-@\t\r\n")


def _sanitize_text_cell(value: str) -> str:
    """Neutralise spreadsheet formula injection in a free-text export cell.

    Text cells in the CSV, XLSX, and IIF writers carry operator- and
    QuickBooks-import-sourced free text (employee/account names, journal memos).
    If such a value begins with ``=``, ``+``, ``-``, ``@`` (or a leading
    tab/CR/newline) Excel and LibreOffice treat the cell as a formula on open —
    and openpyxl stores an ``=``-prefixed string as a live formula cell in the
    saved workbook. Prefixing a single apostrophe forces the whole cell to be
    read as literal text, defusing the payload while leaving normal text
    untouched.

    Only text cells pass through here; numeric/``Decimal`` money cells are
    formatted separately (see :func:`_money_plain`) and are never prefixed, so
    they remain parseable as numbers (a signed ``-150.00`` money value stays a
    number, not text).

    Args:
        value: The raw text cell value.

    Returns:
        The value, apostrophe-prefixed only when it starts with a formula trigger.
    """
    if value and value[0] in _FORMULA_TRIGGERS:
        return "'" + value
    return value


def _money_plain(value: Decimal) -> str:
    """Format money for CSV/IIF: ``0.00`` with no thousands separators."""
    return f"{value:.2f}"


def cell_text(value: CellValue, column: ReportColumn) -> str:
    """Render one cell as display text (money columns get grouped formatting)."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return money(value)
    return str(value)


# =========================================================================== #
# Table builders — service value objects -> ReportTable
# =========================================================================== #
_PAY_PERIOD_LABELS: dict[int, str] = {
    52: "Weekly",
    26: "Bi-weekly",
    24: "Semi-monthly",
    12: "Monthly",
}


def _period_label(pay_period: int) -> str:
    """Human label for a pay-period frequency."""
    return _PAY_PERIOD_LABELS.get(pay_period, f"{pay_period}/year")


def roster_table(rows: list[RosterRow], *, status_filter: str = "all") -> ReportTable:
    """Build the employee-roster table (A1)."""
    columns = (
        ReportColumn("Emp #"),
        ReportColumn("Name"),
        ReportColumn("Status"),
        ReportColumn("Hire date"),
        ReportColumn("Termination"),
        ReportColumn("Province"),
        ReportColumn("Pay type"),
        ReportColumn("Pay rate", is_money=True),
        ReportColumn("Frequency"),
        ReportColumn("Payment"),
    )
    body = tuple(
        ReportRow(
            (
                r.employee_number,
                r.name,
                r.status,
                r.hire_date.isoformat() if r.hire_date else "",
                r.termination_date.isoformat() if r.termination_date else "",
                r.province_of_employment,
                r.pay_type,
                r.pay_rate,
                _period_label(r.pay_period),
                r.payment_method,
            )
        )
        for r in rows
    )
    return ReportTable(
        title="Employee Roster",
        subtitle=f"Filter: {status_filter}",
        columns=columns,
        rows=body,
    )


def register_table(report: RegisterReport) -> ReportTable:
    """Build the per-run payroll register table (B1)."""
    columns = (
        ReportColumn("Emp #"),
        ReportColumn("Name"),
        ReportColumn("Origin"),
        ReportColumn("Gross", is_money=True),
        ReportColumn("Bonus", is_money=True),
        ReportColumn("Fed tax", is_money=True),
        ReportColumn("Prov tax", is_money=True),
        ReportColumn("CPP", is_money=True),
        ReportColumn("CPP2", is_money=True),
        ReportColumn("EI", is_money=True),
        ReportColumn("RPP", is_money=True),
        ReportColumn("Union", is_money=True),
        ReportColumn("Other", is_money=True),
        ReportColumn("Net", is_money=True),
        ReportColumn("Er CPP", is_money=True),
        ReportColumn("Er CPP2", is_money=True),
        ReportColumn("Er EI", is_money=True),
    )
    rows = [
        ReportRow(
            (
                r.employee_number,
                r.name,
                r.origin,
                r.gross,
                r.bonus,
                r.federal_tax,
                r.provincial_tax,
                r.cpp,
                r.cpp2,
                r.ei,
                r.rpp,
                r.union_dues,
                r.other_deductions,
                r.net,
                r.employer_cpp,
                r.employer_cpp2,
                r.employer_ei,
            )
        )
        for r in report.rows
    ]
    t = report.totals
    rows.append(
        ReportRow(
            (
                "",
                "Total",
                "",
                t.gross,
                t.bonus,
                # RunTotals folds fed+prov into income_tax; show it under Fed tax
                # with Prov blank so the row still sums to the same total.
                t.income_tax,
                Decimal("0"),
                t.cpp,
                t.cpp2,
                t.ei,
                t.rpp,
                t.union_dues,
                t.other_deductions,
                t.net,
                t.employer_cpp,
                t.employer_cpp2,
                t.employer_ei,
            ),
            kind="total",
        )
    )
    run = report.run
    subtitle = (
        f"Pay date {run.pay_date.isoformat()} · {_period_label(run.pay_period)} · {run.status}"
    )
    return ReportTable(
        title="Payroll Register", subtitle=subtitle, columns=columns, rows=tuple(rows)
    )


def journal_table(report: JournalReport) -> ReportTable:
    """Build the payroll-journal table (C1): chronological double-entry postings."""
    columns = (
        ReportColumn("Date"),
        ReportColumn("Account"),
        ReportColumn("Debit", is_money=True),
        ReportColumn("Credit", is_money=True),
    )
    rows: list[ReportRow] = []
    for entry in report.entries:
        flag = " (imported)" if entry.origin == "imported" else ""
        rows.append(
            ReportRow(
                (
                    f"{entry.pay_date.isoformat()}  -  Pay run #{entry.pay_run_id}{flag}",
                    "",
                    None,
                    None,
                ),
                kind="group",
            )
        )
        for posting in entry.postings:
            rows.append(
                ReportRow(
                    (
                        entry.pay_date.isoformat(),
                        posting.account,
                        posting.debit if posting.debit else None,
                        posting.credit if posting.credit else None,
                    )
                )
            )
        rows.append(
            ReportRow(("", "Balance", entry.total_debit, entry.total_credit), kind="balance")
        )
    rows.append(
        ReportRow(
            ("", "Grand total", report.grand_total_debit, report.grand_total_credit),
            kind="total",
        )
    )
    subtitle = (
        "Employer-side postings included" if report.include_employer else "Employee-side only"
    )
    return ReportTable(
        title="Payroll Journal",
        subtitle=subtitle,
        columns=columns,
        rows=tuple(rows),
        formats=JOURNAL_FORMATS,
        journal=report,
    )


def general_ledger_table(report: GeneralLedgerReport, *, journal: JournalReport) -> ReportTable:
    """Build the general-ledger table (C2): postings grouped by account.

    The ``journal`` is carried so the same GL can export to IIF (the postings are
    identical — IIF is inherently transaction-oriented).
    """
    columns = (
        ReportColumn("Date"),
        ReportColumn("Pay run"),
        ReportColumn("Debit", is_money=True),
        ReportColumn("Credit", is_money=True),
        ReportColumn("Balance", is_money=True),
    )
    rows: list[ReportRow] = []
    for group in report.groups:
        rows.append(ReportRow((group.account, "", None, None, None), kind="group"))
        for line in group.lines:
            rows.append(
                ReportRow(
                    (
                        line.pay_date.isoformat(),
                        f"#{line.pay_run_id}" + (" (imp)" if line.origin == "imported" else ""),
                        line.debit if line.debit else None,
                        line.credit if line.credit else None,
                        line.balance,
                    )
                )
            )
        rows.append(
            ReportRow(
                (
                    f"Total for {group.account}",
                    "",
                    group.total_debit,
                    group.total_credit,
                    group.closing_balance,
                ),
                kind="subtotal",
            )
        )
    return ReportTable(
        title="General Ledger",
        columns=columns,
        rows=tuple(rows),
        formats=JOURNAL_FORMATS,
        journal=journal,
    )


def trial_balance_table(report: TrialBalanceReport) -> ReportTable:
    """Build the trial-balance table (C3): each account's closing balance as Dr/Cr.

    One row per account (its closing balance in the debit *or* credit column, the
    other cell left blank), then a grand-total row that must balance
    (``ΣDebit == ΣCredit``). PDF/CSV/XLSX only — a trial balance is a balance
    summary, not a posting set, so it has no IIF form.
    """
    columns = (
        ReportColumn("Account"),
        ReportColumn("Debit", is_money=True),
        ReportColumn("Credit", is_money=True),
    )
    rows = [
        ReportRow(
            (
                r.account,
                r.debit if r.debit else None,
                r.credit if r.credit else None,
            )
        )
        for r in report.rows
    ]
    rows.append(
        ReportRow(
            ("Total", report.total_debit, report.total_credit),
            kind="total",
        )
    )
    return ReportTable(title="Trial Balance", columns=columns, rows=tuple(rows))


def payment_register_table(report: PaymentRegisterReport) -> ReportTable:
    """Build the retrospective payment-register table (B3).

    One row per issued cheque/EFT payment, then a grand-total row. PDF/CSV/XLSX
    only — a list of payments, not a posting set, so it has no IIF form. When a
    cheque run could not be reconstructed exactly (an employee's payment method
    changed after the file was generated), a caveat is appended to the subtitle.
    """
    columns = (
        ReportColumn("Pay date"),
        ReportColumn("Method"),
        ReportColumn("Reference"),
        ReportColumn("Emp #"),
        ReportColumn("Payee"),
        ReportColumn("Amount", is_money=True),
    )
    rows = [
        ReportRow(
            (
                r.pay_date.isoformat(),
                r.method,
                r.reference,
                r.employee_number,
                r.name,
                r.amount,
            )
        )
        for r in report.rows
    ]
    rows.append(
        ReportRow(
            (
                "",
                "",
                "",
                "",
                f"Total ({report.cheque_count} cheque / {report.eft_count} EFT)",
                report.total,
            ),
            kind="total",
        )
    )
    subtitle = (
        f"Cheques {money(report.cheque_total)} · EFT {money(report.eft_total)} · "
        f"{report.cheque_count + report.eft_count} payments"
    )
    if not report.reconstruction_exact:
        subtitle += " · some cheque numbers could not be reconstructed exactly"
    return ReportTable(
        title="Payment Register", subtitle=subtitle, columns=columns, rows=tuple(rows)
    )


def cost_of_labour_table(report: CostOfLabourReport) -> ReportTable:
    """Build the employer cost-of-labour table (D1).

    When ``report.by_department`` is set the rows are
    laid out as per-department ``group``/``subtotal`` blocks (mirroring the
    journal/summary tables) with a closing grand total; otherwise the flat
    per-employee layout with a single total row is unchanged.
    """
    columns = (
        ReportColumn("Emp #"),
        ReportColumn("Name"),
        ReportColumn("Earnings", is_money=True),
        ReportColumn("Er CPP", is_money=True),
        ReportColumn("Er CPP2", is_money=True),
        ReportColumn("Er EI", is_money=True),
        ReportColumn("Total cost", is_money=True),
    )
    tot = report.total
    total_row = ReportRow(
        (
            "",
            tot.name,
            tot.earnings,
            tot.employer_cpp,
            tot.employer_cpp2,
            tot.employer_ei,
            tot.total_cost,
        ),
        kind="total",
    )
    if report.by_department:
        rows: list[ReportRow] = []
        for group in report.groups:
            rows.append(
                ReportRow((group.department, "", None, None, None, None, None), kind="group")
            )
            rows.extend(ReportRow(_cost_row_cells(r)) for r in group.rows)
            sub = group.subtotal
            rows.append(
                ReportRow(
                    (
                        "",
                        sub.name,
                        sub.earnings,
                        sub.employer_cpp,
                        sub.employer_cpp2,
                        sub.employer_ei,
                        sub.total_cost,
                    ),
                    kind="subtotal",
                )
            )
        rows.append(total_row)
        return ReportTable(
            title="Employer Cost of Labour",
            subtitle="Grouped by department",
            columns=columns,
            rows=tuple(rows),
        )
    body = [ReportRow(_cost_row_cells(r)) for r in report.rows]
    body.append(total_row)
    return ReportTable(title="Employer Cost of Labour", columns=columns, rows=tuple(body))


def _cost_row_cells(r: CostOfLabourRow) -> tuple[CellValue, ...]:
    """The seven presentation cells for one cost-of-labour employee row (D1)."""
    return (
        r.employee_number,
        r.name,
        r.earnings,
        r.employer_cpp,
        r.employer_cpp2,
        r.employer_ei,
        r.total_cost,
    )


def remittance_recap_table(summaries: list[RemittanceSummary], *, tax_year: int) -> ReportTable:
    """Build the PD7A remittance recap table (E1)."""
    columns = (
        ReportColumn("Period"),
        ReportColumn("Due date"),
        ReportColumn("Income tax", is_money=True),
        ReportColumn("CPP (ee)", is_money=True),
        ReportColumn("CPP (er)", is_money=True),
        ReportColumn("CPP2 (ee)", is_money=True),
        ReportColumn("CPP2 (er)", is_money=True),
        ReportColumn("EI (ee)", is_money=True),
        ReportColumn("EI (er)", is_money=True),
        ReportColumn("Total", is_money=True),
        ReportColumn("Status"),
    )
    rows: list[ReportRow] = []
    for s in summaries:
        rows.append(
            ReportRow(
                (
                    s.period.label,
                    s.period.due_date.isoformat(),
                    s.total_tax,
                    s.cpp_employee,
                    s.cpp_employer,
                    s.cpp2_employee,
                    s.cpp2_employer,
                    s.ei_employee,
                    s.ei_employer,
                    s.total_remittance,
                    s.status,
                )
            )
        )
    rows.append(
        ReportRow(
            (
                "Total",
                "",
                sum((s.total_tax for s in summaries), Decimal("0")),
                sum((s.cpp_employee for s in summaries), Decimal("0")),
                sum((s.cpp_employer for s in summaries), Decimal("0")),
                sum((s.cpp2_employee for s in summaries), Decimal("0")),
                sum((s.cpp2_employer for s in summaries), Decimal("0")),
                sum((s.ei_employee for s in summaries), Decimal("0")),
                sum((s.ei_employer for s in summaries), Decimal("0")),
                sum((s.total_remittance for s in summaries), Decimal("0")),
                "",
            ),
            kind="total",
        )
    )
    return ReportTable(
        title="Remittance Recap (PD7A)",
        subtitle=f"Tax year {tax_year}",
        columns=columns,
        rows=tuple(rows),
    )


def t4_reconciliation_table(report: T4ReconReport) -> ReportTable:
    """Build the T4 reconciliation table (E2), with a discrepancy flag column.

    Each metric shows the summed ledger figure, the T4 box, and their delta.
    Boxes 24/26 compare against the capped expected value, so an over-cap
    employee shows Δ 0 (expected), not a false discrepancy.
    """
    columns = (
        ReportColumn("Emp #"),
        ReportColumn("Name"),
        ReportColumn("Metric"),
        ReportColumn("Ledger", is_money=True),
        ReportColumn("T4 box", is_money=True),
        ReportColumn("Delta", is_money=True),
        ReportColumn("Flag"),
    )
    metrics = (
        ("Box 14 employment income", "employment_income_ledger", "box_14"),
        ("Box 16 CPP", "cpp_ledger", "box_16"),
        ("Box 16A CPP2", "cpp2_ledger", "box_16a"),
        ("Box 18 EI", "ei_ledger", "box_18"),
        ("Box 20 RPP", "rpp_ledger", "box_20"),
        ("Box 22 income tax", "income_tax_ledger", "box_22"),
        ("Box 44 union dues", "union_dues_ledger", "box_44"),
        ("Box 46 charitable", "charitable_ledger", "box_46"),
        ("Box 24 EI insurable (cap)", "insurable_expected", "box_24"),
        ("Box 26 CPP pensionable (cap)", "pensionable_expected", "box_26"),
    )
    rows: list[ReportRow] = []
    for r in report.rows:
        for idx, (label, ledger_attr, box_attr) in enumerate(metrics):
            ledger_value: Decimal = getattr(r, ledger_attr)
            box_value: Decimal = getattr(r, box_attr)
            delta = ledger_value - box_value
            flag = "!" if delta != Decimal("0") else ""
            rows.append(
                ReportRow(
                    (
                        r.employee_number if idx == 0 else "",
                        r.name if idx == 0 else "",
                        label,
                        ledger_value,
                        box_value,
                        delta,
                        flag,
                    ),
                    kind="group" if idx == 0 else "data",
                )
            )
    if not report.slips_present:
        # Year-End has not been run for this year — nothing to reconcile against.
        # The report is strictly read-only (it never generates slips), so prompt
        # the operator instead of showing a misleading "all reconcile" (G1 #5).
        subtitle = f"No T4 slips for {report.tax_year} — run Year-End first to generate them"
    elif report.any_discrepancy:
        subtitle = "Discrepancies found — review flagged rows"
    else:
        subtitle = "All boxes reconcile"
    return ReportTable(
        title=f"T4 Reconciliation — {report.tax_year}",
        subtitle=subtitle,
        columns=columns,
        rows=tuple(rows),
    )


def employee_detail_table(report: EmployeeDetailReport) -> ReportTable:
    """Build the per-employee detail table (A2), with a YTD footer."""
    columns = (
        ReportColumn("Pay date"),
        ReportColumn("Origin"),
        ReportColumn("Gross", is_money=True),
        ReportColumn("Bonus", is_money=True),
        ReportColumn("Fed tax", is_money=True),
        ReportColumn("Prov tax", is_money=True),
        ReportColumn("CPP", is_money=True),
        ReportColumn("CPP2", is_money=True),
        ReportColumn("EI", is_money=True),
        ReportColumn("RPP", is_money=True),
        ReportColumn("Union", is_money=True),
        ReportColumn("Other", is_money=True),
        ReportColumn("Net", is_money=True),
    )
    rows = [
        ReportRow(
            (
                line.pay_date.isoformat(),
                line.origin,
                line.gross,
                line.bonus,
                line.federal_tax,
                line.provincial_tax,
                line.cpp,
                line.cpp2,
                line.ei,
                line.rpp,
                line.union_dues,
                line.other_deductions,
                line.net,
            )
        )
        for line in report.lines
    ]
    ytd = report.ytd
    rows.append(
        ReportRow(
            (
                "Year-to-date",
                "",
                ytd.gross,
                ytd.bonus,
                ytd.federal_tax,
                ytd.provincial_tax,
                ytd.cpp,
                ytd.cpp2,
                ytd.ei,
                ytd.rpp,
                ytd.union_dues,
                ytd.other_deductions,
                ytd.net,
            ),
            kind="total",
        )
    )
    emp = report.employee
    subtitle = f"{emp.full_name} (#{emp.employee_number}) · {report.tax_year}"
    return ReportTable(
        title="Employee Detail", subtitle=subtitle, columns=columns, rows=tuple(rows)
    )


def payroll_summary_table(report: PayrollSummaryReport) -> ReportTable:
    """Build the payroll-summary table (B2), native and imported split."""
    columns = (
        ReportColumn("Emp #"),
        ReportColumn("Name"),
        ReportColumn("Set"),
        ReportColumn("Gross", is_money=True),
        ReportColumn("Bonus", is_money=True),
        ReportColumn("Fed tax", is_money=True),
        ReportColumn("Prov tax", is_money=True),
        ReportColumn("CPP", is_money=True),
        ReportColumn("CPP2", is_money=True),
        ReportColumn("EI", is_money=True),
        ReportColumn("RPP", is_money=True),
        ReportColumn("Union", is_money=True),
        ReportColumn("Other", is_money=True),
        ReportColumn("Net", is_money=True),
    )
    rows: list[ReportRow] = []

    def emit(section_rows: list[PayrollSummaryRow], total: PayrollSummaryRow, label: str) -> None:
        if not section_rows:
            return
        rows.append(
            ReportRow(
                (label, "", "", None, None, None, None, None, None, None, None, None, None, None),
                kind="group",
            )
        )
        for r in section_rows:
            rows.append(
                ReportRow(
                    (
                        r.employee_number,
                        r.name,
                        r.origin_kind,
                        r.gross,
                        r.bonus,
                        r.federal_tax,
                        r.provincial_tax,
                        r.cpp,
                        r.cpp2,
                        r.ei,
                        r.rpp,
                        r.union_dues,
                        r.other_deductions,
                        r.net,
                    )
                )
            )
        rows.append(
            ReportRow(
                (
                    "",
                    total.name,
                    total.origin_kind,
                    total.gross,
                    total.bonus,
                    total.federal_tax,
                    total.provincial_tax,
                    total.cpp,
                    total.cpp2,
                    total.ei,
                    total.rpp,
                    total.union_dues,
                    total.other_deductions,
                    total.net,
                ),
                kind="subtotal",
            )
        )

    emit(report.native_rows, report.native_total, "Native")
    emit(report.imported_rows, report.imported_total, "Imported")
    subtitle = f"{report.start.isoformat()} to {report.end.isoformat()}"
    return ReportTable(
        title="Payroll Summary", subtitle=subtitle, columns=columns, rows=tuple(rows)
    )


# =========================================================================== #
# CSV writer
# =========================================================================== #
def write_csv(table: ReportTable, out_path: Path | str) -> Path:
    """Write a report table as CSV (money as plain ``0.00`` strings).

    Args:
        table: The report to serialize.
        out_path: Destination ``.csv`` path (parent directory must exist).

    Returns:
        The written path.
    """
    target = Path(out_path)
    # UTF-8 with BOM so Excel on Windows detects the encoding and renders
    # French-Canadian accents (and any other non-ASCII) correctly.
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow([column.header for column in table.columns])
        for row in table.rows:
            writer.writerow(_csv_cells(row, table.columns))
    return target


def _csv_cells(row: ReportRow, columns: tuple[ReportColumn, ...]) -> list[str]:
    """Render a row's cells for CSV: money as plain decimals, else as text."""
    out: list[str] = []
    for value, _column in zip(row.cells, columns, strict=True):
        if value is None:
            out.append("")
        elif isinstance(value, Decimal):
            out.append(_money_plain(value))
        else:
            # Free-text cell — neutralise spreadsheet formula injection (money
            # cells above are numeric and deliberately left unprefixed).
            out.append(_sanitize_text_cell(str(value)))
    return out


# =========================================================================== #
# XLSX writer
# =========================================================================== #
_XLSX_MONEY_FORMAT = "#,##0.00"
_HEADER_FILL = PatternFill("solid", fgColor="F0F0F0")
_GROUP_FILL = PatternFill("solid", fgColor="E8EEF5")


def write_xlsx(table: ReportTable, out_path: Path | str) -> Path:
    """Write a report table as an XLSX workbook (money as real Decimals).

    Money cells carry the exact :class:`~decimal.Decimal` value with a
    ``#,##0.00`` number format — no float is introduced. Excel keeps
    full precision.

    Args:
        table: The report to serialize.
        out_path: Destination ``.xlsx`` path (parent directory must exist).

    Returns:
        The written path.
    """
    target = Path(out_path)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _sheet_title(table.title)

    row_index = 1
    title_cell = sheet.cell(row=row_index, column=1, value=table.title)
    title_cell.font = Font(bold=True, size=13)
    row_index += 1
    if table.subtitle:
        sheet.cell(row=row_index, column=1, value=table.subtitle).font = Font(italic=True)
        row_index += 1
    row_index += 1  # blank spacer row

    header_row = row_index
    for col_index, column in enumerate(table.columns, start=1):
        cell = sheet.cell(row=header_row, column=col_index, value=column.header)
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL
        if column.is_money:
            cell.alignment = Alignment(horizontal="right")
    row_index += 1

    for row in table.rows:
        emphasize = row.kind in ("total", "subtotal", "balance")
        is_group = row.kind == "group"
        for col_index, (value, _column) in enumerate(
            zip(row.cells, table.columns, strict=True), start=1
        ):
            cell = sheet.cell(row=row_index, column=col_index)
            if isinstance(value, Decimal):
                cell.value = value
                cell.number_format = _XLSX_MONEY_FORMAT
                cell.alignment = Alignment(horizontal="right")
            elif value is not None:
                # Free-text cell — neutralise spreadsheet formula injection so an
                # ``=``-prefixed value is stored as a literal string, never a live
                # formula cell (money cells above are numeric and deliberately
                # left unprefixed). Mirrors the CSV/IIF writers.
                cell.value = _sanitize_text_cell(value)
            if emphasize:
                cell.font = Font(bold=True)
            if is_group:
                cell.font = Font(bold=True)
                cell.fill = _GROUP_FILL
        row_index += 1

    _autosize_columns(sheet, table)
    workbook.save(target)
    return target


def _sheet_title(title: str) -> str:
    """Sanitise a report title into a valid (<=31 char) worksheet name."""
    cleaned = "".join(ch for ch in title if ch not in "[]:*?/\\")
    return cleaned[:31] or "Report"


def _autosize_columns(sheet: Any, table: ReportTable) -> None:
    """Set a reasonable column width from the header and cell text lengths."""
    from openpyxl.utils import get_column_letter

    for col_index, column in enumerate(table.columns, start=1):
        width = len(column.header)
        for row in table.rows:
            value = row.cells[col_index - 1]
            width = max(width, len(cell_text(value, column)))
        sheet.column_dimensions[get_column_letter(col_index)].width = min(max(width + 2, 8), 40)


# =========================================================================== #
# PDF writer
# =========================================================================== #
def write_pdf(table: ReportTable, out_path: Path | str) -> Path:
    """Write a report table as a PDF (reportlab; paystub-style conventions).

    Wide tables (more than six columns) render in landscape. Money is
    right-aligned and formatted with thousands separators; total/subtotal/balance
    rows are bold, group rows shaded.

    Args:
        table: The report to serialize.
        out_path: Destination ``.pdf`` path (parent directory must exist).

    Returns:
        The written path.
    """
    target = Path(out_path)
    landscape_mode = len(table.columns) > 6
    page_size = landscape(letter) if landscape_mode else letter
    doc = SimpleDocTemplate(
        str(target),
        pagesize=page_size,
        topMargin=0.5 * inch,
        bottomMargin=0.5 * inch,
        leftMargin=0.5 * inch,
        rightMargin=0.5 * inch,
        title=table.title,
    )
    sheet = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle", parent=sheet["Title"], fontName=_BOLD_FONT, fontSize=15, spaceAfter=2
    )
    subtitle_style = ParagraphStyle(
        "ReportSubtitle",
        parent=sheet["Normal"],
        fontName=_BASE_FONT,
        fontSize=9,
        textColor=colors.HexColor("#555555"),
        spaceAfter=8,
    )
    story: list[object] = [Paragraph(table.title, title_style)]
    if table.subtitle:
        story.append(Paragraph(table.subtitle, subtitle_style))
    story.append(Spacer(1, 4))
    story.append(_pdf_table(table, page_size[0] - inch))
    doc.build(story)
    return target


def _pdf_table(table: ReportTable, available_width: float) -> Table:
    """Build the reportlab Table for a report, sized to the page width."""
    header = [column.header for column in table.columns]
    data: list[list[str]] = [header]
    for row in table.rows:
        data.append(
            [
                _pdf_cell(value, column)
                for value, column in zip(row.cells, table.columns, strict=True)
            ]
        )

    col_widths = _pdf_column_widths(table, available_width)
    pdf = Table(data, colWidths=col_widths, repeatRows=1)
    style: list[tuple[Any, ...]] = [
        ("FONT", (0, 0), (-1, 0), _BOLD_FONT, 7),
        ("FONT", (0, 1), (-1, -1), _BASE_FONT, 7),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f0f0")),
        ("LINEBELOW", (0, 0), (-1, 0), 0.5, colors.HexColor("#999999")),
        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    for col_index, column in enumerate(table.columns):
        if column.is_money:
            style.append(("ALIGN", (col_index, 0), (col_index, -1), "RIGHT"))
    for row_index, row in enumerate(table.rows, start=1):
        if row.kind in ("total", "subtotal", "balance"):
            style.append(("FONT", (0, row_index), (-1, row_index), _BOLD_FONT, 7))
            style.append(
                ("LINEABOVE", (0, row_index), (-1, row_index), 0.4, colors.HexColor("#999999"))
            )
        elif row.kind == "group":
            style.append(
                ("BACKGROUND", (0, row_index), (-1, row_index), colors.HexColor("#e8eef5"))
            )
            style.append(("FONT", (0, row_index), (-1, row_index), _BOLD_FONT, 7))
    pdf.setStyle(TableStyle(style))
    return pdf


def _pdf_cell(value: CellValue, column: ReportColumn) -> str:
    """Render one PDF cell as display text."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return money(value)
    return str(value)


def _pdf_column_widths(table: ReportTable, available_width: float) -> list[float]:
    """Allocate column widths: text columns get more weight than money columns."""
    weights = [1.6 if not column.is_money else 1.0 for column in table.columns]
    total_weight = sum(weights)
    return [available_width * (w / total_weight) for w in weights]


# =========================================================================== #
# IIF writer (QuickBooks Desktop general journal)
# =========================================================================== #
_IIF_HEADER = (
    "!TRNS\tTRNSTYPE\tDATE\tACCNT\tNAME\tAMOUNT\tMEMO",
    "!SPL\tTRNSTYPE\tDATE\tACCNT\tNAME\tAMOUNT\tMEMO",
    "!ENDTRNS",
)
_IIF_TRNSTYPE = "GENERAL JOURNAL"


def write_journal_iif(journal: JournalReport, out_path: Path | str) -> Path:
    """Write the payroll journal as a QuickBooks-Desktop IIF file (C1/C2).

    Emits one IIF ``GENERAL JOURNAL`` transaction per pay run: the first posting
    is the ``TRNS`` line, the rest are ``SPL`` lines, closed by ``ENDTRNS``.
    Amounts are signed (**debit positive, credit negative**); each transaction
    nets to zero because the postings balance. Output is deterministic (entries
    and postings in stored order), tab-delimited, dates ``MM/DD/YYYY``.

    Args:
        journal: The journal whose entries to serialize.
        out_path: Destination ``.iif`` path (parent directory must exist).

    Returns:
        The written path.

    Raises:
        ValueError: If the journal has no entries.
    """
    if not journal.entries:
        raise ValueError("No journal entries to export")
    target = Path(out_path)
    lines: list[str] = list(_IIF_HEADER)
    for entry in journal.entries:
        posted = entry.pay_date.strftime("%m/%d/%Y")
        memo = f"Payroll pay run #{entry.pay_run_id}"
        if entry.origin == "imported":
            memo += " (imported)"
        for index, posting in enumerate(entry.postings):
            marker = "TRNS" if index == 0 else "SPL"
            amount = posting.debit - posting.credit
            lines.append(
                "\t".join(
                    (
                        marker,
                        _IIF_TRNSTYPE,
                        posted,
                        # ACCNT and MEMO are free text — neutralise formula
                        # injection; AMOUNT stays a plain (possibly signed) number.
                        _sanitize_text_cell(posting.account),
                        "",  # NAME (unused — journal is account-only)
                        _money_plain(amount),
                        _sanitize_text_cell(memo),
                    )
                )
            )
        lines.append("ENDTRNS")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


# =========================================================================== #
# Uniform dispatch
# =========================================================================== #
def write_report(table: ReportTable, fmt: str, out_path: Path | str) -> Path:
    """Serialize a report table to ``fmt`` (the uniform export entry point).

    Args:
        table: The report to export (also supplies IIF postings for journal/GL).
        fmt: One of :data:`FORMAT_PDF` / :data:`FORMAT_CSV` / :data:`FORMAT_XLSX`
            / :data:`FORMAT_IIF`. Must be listed in ``table.formats``.
        out_path: Destination path.

    Returns:
        The written path.

    Raises:
        ValueError: If ``fmt`` is not applicable to this report.
    """
    if fmt not in table.formats:
        raise ValueError(f"format {fmt!r} is not available for {table.title!r}")
    if fmt == FORMAT_CSV:
        return write_csv(table, out_path)
    if fmt == FORMAT_XLSX:
        return write_xlsx(table, out_path)
    if fmt == FORMAT_PDF:
        return write_pdf(table, out_path)
    if fmt == FORMAT_IIF:
        if table.journal is None:  # pragma: no cover - guarded by formats
            raise ValueError("IIF export requires a journal posting source")
        return write_journal_iif(table.journal, out_path)
    raise ValueError(f"unknown export format {fmt!r}")  # pragma: no cover
