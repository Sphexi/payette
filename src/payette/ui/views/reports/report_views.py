# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The report panels (implementing the reporting catalogue).

Each report is a thin :class:`~payette.ui.views.reports.base.ReportDialog`
subclass: it builds its catalogue-specified filter controls in
:meth:`build_filters` and assembles its report in :meth:`build_table` by calling
the read-only reporting service and the matching
:mod:`payette.output.reports` table builder. All rendering, the uniform export
picker, and the worker plumbing live in the base class. These are
modeless :class:`~payette.ui.panels.base.WorkspacePanel`\\s (each with a stable
``PANEL_ID``), so several reports can be open and compared side by side.

Reports (scope IDs):

* A1 :class:`RosterReportDialog` — employee roster.
* B1 :class:`RegisterReportDialog` — per-run payroll register.
* C1 :class:`JournalReportDialog` — payroll journal (double-entry).
* C2 :class:`GeneralLedgerReportDialog` — general ledger.
* C3 :class:`TrialBalanceReportDialog` — trial balance.
* D1 :class:`CostOfLabourReportDialog` — employer cost of labour.
* E1 :class:`RemittanceRecapReportDialog` — PD7A remittance recap.
* E2 :class:`T4ReconciliationReportDialog` — T4-vs-ledger reconciliation.
* A2 :class:`EmployeeDetailReportDialog` — per-employee detail.
* B2 :class:`PayrollSummaryReportDialog` — payroll summary over a range.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QWidget

from payette.output.reports import (
    ReportTable,
    cost_of_labour_table,
    employee_detail_table,
    general_ledger_table,
    journal_table,
    payment_register_table,
    payroll_summary_table,
    register_table,
    remittance_recap_table,
    roster_table,
    t4_reconciliation_table,
    trial_balance_table,
)
from payette.services import (
    MONTHLY,
    QUARTERLY,
    RemitterFrequency,
    cost_of_labour,
    employee_detail,
    employee_roster,
    general_ledger,
    list_employees,
    list_runs,
    payment_register,
    payroll_journal,
    payroll_register,
    payroll_summary,
    remittance_recap,
    t4_reconciliation,
    trial_balance,
)
from payette.ui.views.reports.base import ReportDialog

# Pay-period frequency labels for the selectors (periods/year → label).
_PERIOD_CHOICES: tuple[tuple[str, int | None], ...] = (
    ("All frequencies", None),
    ("Weekly (52)", 52),
    ("Bi-weekly (26)", 26),
    ("Semi-monthly (24)", 24),
    ("Monthly (12)", 12),
)

_REMITTER_CHOICES: tuple[tuple[str, RemitterFrequency], ...] = (
    ("Monthly", MONTHLY),
    ("Quarterly", QUARTERLY),
)


# =========================================================================== #
# A1 — Employee roster
# =========================================================================== #
class RosterReportDialog(ReportDialog):
    """Employee roster (A1) with an active/terminated status filter."""

    PANEL_ID = "report_roster"
    PANEL_TITLE = "Employee Roster"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the roster report panel."""
        super().__init__(parent, title="Employee Roster", db_path=db_path)

    def build_filters(self) -> None:
        """Add the status filter combo (All / Active / Terminated).

        The shown label is proper-cased; the
        stored data stays the lowercase filter value the report service expects.
        """
        self._status_combo = self._add_combo("Status:")
        for value, label in (("all", "All"), ("active", "Active"), ("terminated", "Terminated")):
            self._status_combo.addItem(label, value)

    def build_table(self) -> ReportTable:
        """Assemble the roster for the selected status filter."""
        status = str(self._status_combo.currentData() or "all")
        rows = employee_roster(status_filter=status, db_path=self._db_path)
        return roster_table(rows, status_filter=status)


# =========================================================================== #
# B1 — Payroll register (per run)
# =========================================================================== #
class RegisterReportDialog(ReportDialog):
    """Per-run payroll register (B1) with a run selector."""

    PANEL_ID = "report_register"
    PANEL_TITLE = "Payroll Register"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the payroll-register report panel."""
        super().__init__(parent, title="Payroll Register", db_path=db_path)

    def build_filters(self) -> None:
        """Populate the run selector (pay date · frequency · status)."""
        self._run_combo = self._add_combo("Pay run:")
        for run in list_runs(db_path=self._db_path):
            if run.id is None:  # pragma: no cover - persisted runs carry an id
                continue
            label = f"{run.pay_date.isoformat()} · {_period_label(run.pay_period)} · {run.status}"
            self._run_combo.addItem(label, run.id)

    def build_table(self) -> ReportTable | None:
        """Assemble the register for the selected run, or ``None`` if no run."""
        run_id = self._run_combo.currentData()
        if run_id is None:
            return None
        report = payroll_register(int(run_id), db_path=self._db_path)
        return register_table(report)


# =========================================================================== #
# B3 — Retrospective payment register
# =========================================================================== #
class PaymentRegisterReportDialog(ReportDialog):
    """Retrospective payment register (B3): every cheque/EFT payment issued in a year."""

    PANEL_ID = "report_payment_register"
    PANEL_TITLE = "Payment Register"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the payment-register report panel."""
        super().__init__(parent, title="Payment Register", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox (payments are listed for the selected year)."""
        self._year_spin = self._add_year_spin()

    def build_table(self) -> ReportTable:
        """Assemble the payment register for the selected year."""
        report = payment_register(tax_year=self._year_spin.value(), db_path=self._db_path)
        return payment_register_table(report)


# =========================================================================== #
# C1 — Payroll journal
# =========================================================================== #
class JournalReportDialog(ReportDialog):
    """Payroll journal (C1): chronological double-entry postings."""

    PANEL_ID = "report_journal"
    PANEL_TITLE = "Payroll Journal"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the payroll-journal report panel."""
        super().__init__(parent, title="Payroll Journal", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox and the imported / employer-side toggles."""
        self._year_spin = self._add_year_spin()
        self._imported_box = self._add_checkbox("Include imported", checked=False)
        self._employer_box = self._add_checkbox("Include employer-side", checked=True)

    def build_table(self) -> ReportTable:
        """Assemble the journal for the current filters."""
        report = payroll_journal(
            tax_year=self._year_spin.value(),
            include_imported=self._imported_box.isChecked(),
            include_employer=self._employer_box.isChecked(),
            db_path=self._db_path,
        )
        return journal_table(report)


# =========================================================================== #
# C2 — General ledger
# =========================================================================== #
class GeneralLedgerReportDialog(ReportDialog):
    """General ledger (C2): the journal postings grouped by account."""

    PANEL_ID = "report_general_ledger"
    PANEL_TITLE = "General Ledger"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the general-ledger report panel."""
        super().__init__(parent, title="General Ledger", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox and the imported / employer-side toggles."""
        self._year_spin = self._add_year_spin()
        self._imported_box = self._add_checkbox("Include imported", checked=False)
        self._employer_box = self._add_checkbox("Include employer-side", checked=True)

    def build_table(self) -> ReportTable:
        """Assemble the GL (and its journal source, for IIF export)."""
        year = self._year_spin.value()
        include_imported = self._imported_box.isChecked()
        include_employer = self._employer_box.isChecked()
        report = general_ledger(
            tax_year=year,
            include_imported=include_imported,
            include_employer=include_employer,
            db_path=self._db_path,
        )
        journal = payroll_journal(
            tax_year=year,
            include_imported=include_imported,
            include_employer=include_employer,
            db_path=self._db_path,
        )
        return general_ledger_table(report, journal=journal)


# =========================================================================== #
# C3 — Trial balance
# =========================================================================== #
class TrialBalanceReportDialog(ReportDialog):
    """Trial balance (C3): each account's closing balance as a debit/credit row."""

    PANEL_ID = "report_trial_balance"
    PANEL_TITLE = "Trial Balance"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the trial-balance report panel."""
        super().__init__(parent, title="Trial Balance", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox and the imported / employer-side toggles."""
        self._year_spin = self._add_year_spin()
        self._imported_box = self._add_checkbox("Include imported", checked=False)
        self._employer_box = self._add_checkbox("Include employer-side", checked=True)

    def build_table(self) -> ReportTable:
        """Assemble the trial balance for the current filters."""
        report = trial_balance(
            tax_year=self._year_spin.value(),
            include_imported=self._imported_box.isChecked(),
            include_employer=self._employer_box.isChecked(),
            db_path=self._db_path,
        )
        return trial_balance_table(report)


# =========================================================================== #
# D1 — Employer cost of labour
# =========================================================================== #
class CostOfLabourReportDialog(ReportDialog):
    """Employer cost of labour (D1): earnings + employer contributions."""

    PANEL_ID = "report_cost_of_labour"
    PANEL_TITLE = "Employer Cost of Labour"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the cost-of-labour report panel."""
        super().__init__(parent, title="Employer Cost of Labour", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox and the department break-down toggle."""
        self._year_spin = self._add_year_spin()
        self._by_department_box = self._add_checkbox("Break down by department", checked=False)

    def build_table(self) -> ReportTable:
        """Assemble the cost of labour for the selected year."""
        report = cost_of_labour(
            tax_year=self._year_spin.value(),
            by_department=self._by_department_box.isChecked(),
            db_path=self._db_path,
        )
        return cost_of_labour_table(report)


# =========================================================================== #
# E1 — Remittance / PD7A recap
# =========================================================================== #
class RemittanceRecapReportDialog(ReportDialog):
    """PD7A remittance recap (E1) with a year + monthly/quarterly selector."""

    PANEL_ID = "report_remittance_recap"
    PANEL_TITLE = "Remittance Recap"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the remittance-recap report panel."""
        super().__init__(parent, title="Remittance Recap", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox and the remitter-frequency combo."""
        self._year_spin = self._add_year_spin()
        self._frequency_combo = self._add_combo("Frequency:")
        for label, value in _REMITTER_CHOICES:
            self._frequency_combo.addItem(label, value)

    def build_table(self) -> ReportTable:
        """Assemble the remittance recap for the selected year and frequency."""
        year = self._year_spin.value()
        frequency = self._frequency_combo.currentData()
        if frequency not in (MONTHLY, QUARTERLY):
            frequency = MONTHLY
        summaries = remittance_recap(year, frequency, db_path=self._db_path)
        return remittance_recap_table(summaries, tax_year=year)


# =========================================================================== #
# E2 — T4 reconciliation
# =========================================================================== #
class T4ReconciliationReportDialog(ReportDialog):
    """T4-vs-ledger reconciliation (E2) for a tax year.

    Strictly read-only: it compares against the *stored* T4 slips and never
    generates them. When Year-End has not been run for the year the report is
    empty and its subtitle prompts the operator to run Year-End first.
    When slips do exist, reconciliation resolves the year's CPP/EI maximums from
    the active CRA edition; with no edition downloaded the service raises and the
    base dialog surfaces an informational message with an empty table.
    """

    PANEL_ID = "report_t4_reconciliation"
    PANEL_TITLE = "T4 Reconciliation"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the T4-reconciliation report panel."""
        super().__init__(parent, title="T4 Reconciliation", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox."""
        self._year_spin = self._add_year_spin()

    def build_table(self) -> ReportTable:
        """Assemble the T4 reconciliation for the selected year."""
        report = t4_reconciliation(self._year_spin.value(), db_path=self._db_path)
        return t4_reconciliation_table(report)


# =========================================================================== #
# A2 — Per-employee detail
# =========================================================================== #
class EmployeeDetailReportDialog(ReportDialog):
    """Per-employee detail (A2): full-year run history + YTD footer."""

    PANEL_ID = "report_employee_detail"
    PANEL_TITLE = "Employee Detail"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the employee-detail report panel."""
        super().__init__(parent, title="Employee Detail", db_path=db_path)

    def build_filters(self) -> None:
        """Add the employee selector, tax-year spinbox, and imported toggle."""
        self._employee_combo = self._add_combo("Employee:")
        for employee in list_employees(db_path=self._db_path):
            if employee.id is None:  # pragma: no cover - persisted employees carry an id
                continue
            self._employee_combo.addItem(
                f"#{employee.employee_number} {employee.full_name}", employee.id
            )
        self._year_spin = self._add_year_spin()
        self._imported_box = self._add_checkbox("Include imported", checked=True)

    def build_table(self) -> ReportTable | None:
        """Assemble the detail for the selected employee, or ``None`` if none."""
        employee_id = self._employee_combo.currentData()
        if employee_id is None:
            return None
        report = employee_detail(
            int(employee_id),
            self._year_spin.value(),
            include_imported=self._imported_box.isChecked(),
            db_path=self._db_path,
        )
        return employee_detail_table(report)


# =========================================================================== #
# B2 — Payroll summary
# =========================================================================== #
class PayrollSummaryReportDialog(ReportDialog):
    """Payroll summary over a year (B2), native/imported split."""

    PANEL_ID = "report_payroll_summary"
    PANEL_TITLE = "Payroll Summary"

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Open the payroll-summary report panel."""
        super().__init__(parent, title="Payroll Summary", db_path=db_path)

    def build_filters(self) -> None:
        """Add the tax-year spinbox, pay-period combo, and imported toggle."""
        self._year_spin = self._add_year_spin()
        self._period_combo = self._add_combo("Pay period:")
        for label, value in _PERIOD_CHOICES:
            self._period_combo.addItem(label, value)
        self._imported_box = self._add_checkbox("Include imported", checked=True)

    def build_table(self) -> ReportTable:
        """Assemble the payroll summary for the selected year/period."""
        report = payroll_summary(
            tax_year=self._year_spin.value(),
            pay_period=self._period_combo.currentData(),
            include_imported=self._imported_box.isChecked(),
            db_path=self._db_path,
        )
        return payroll_summary_table(report)


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
_PERIOD_LABELS: dict[int, str] = {52: "Weekly", 26: "Bi-weekly", 24: "Semi-monthly", 12: "Monthly"}


def _period_label(pay_period: int) -> str:
    """Human label for a pay-period frequency (periods/year)."""
    return _PERIOD_LABELS.get(pay_period, f"{pay_period}/year")
