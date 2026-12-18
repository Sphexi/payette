# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The workspace panel registry and the Windows-menu layout.

One place that names every :class:`~payette.ui.panels.base.WorkspacePanel` the
workspace can host, which of them open by default on unlock, and how they are
grouped in the **Windows** menu. The first phase shipped only the three
read-only *glance* panels; a later phase converts the former modal view
dialogs — Remittances, Year-End, ROE, Import Batches, and the reports — into
modeless panels and adds them here.

Kept separate from :mod:`payette.ui.panels` (which owns the glance panels) so this
module can import the converted panels from :mod:`payette.ui.views` and
:mod:`payette.ui.views.reports` without those packages depending back on the
registry. :class:`~payette.ui.workspace.Workspace` reads
:data:`ALL_PANEL_CLASSES` / :data:`DEFAULT_PANEL_CLASSES`;
:class:`~payette.ui.main_window.MainWindow` reads :data:`WINDOWS_MENU_GROUPS`.
"""

from __future__ import annotations

from payette.ui.dialogs import ImportBatchesDialog
from payette.ui.panels import DashboardPanel, EmployeeRosterPanel, PayRunsPanel, WorkspacePanel
from payette.ui.views import (
    RemittanceView,
    RoeView,
    RqRemittanceView,
    T4AView,
    TaxEditionsView,
    YearEndView,
)
from payette.ui.views.reports import (
    CostOfLabourReportDialog,
    EmployeeDetailReportDialog,
    GeneralLedgerReportDialog,
    JournalReportDialog,
    PaymentRegisterReportDialog,
    PayrollSummaryReportDialog,
    RegisterReportDialog,
    RemittanceRecapReportDialog,
    RosterReportDialog,
    T4ReconciliationReportDialog,
    TrialBalanceReportDialog,
)

# Every panel class the workspace can host, keyed later by ``PANEL_ID``. Each id
# must be unique across this tuple (the Home glance panels, the converted view
# panels, and the eleven report panels).
ALL_PANEL_CLASSES: tuple[type[WorkspacePanel], ...] = (
    # Home — the read-only glance panels.
    DashboardPanel,
    EmployeeRosterPanel,
    PayRunsPanel,
    # Converted standalone view panels.
    RemittanceView,
    RqRemittanceView,
    YearEndView,
    T4AView,
    RoeView,
    ImportBatchesDialog,
    TaxEditionsView,
    # Converted report panels — the reporting catalogue.
    RosterReportDialog,
    EmployeeDetailReportDialog,
    RegisterReportDialog,
    PayrollSummaryReportDialog,
    PaymentRegisterReportDialog,
    JournalReportDialog,
    GeneralLedgerReportDialog,
    TrialBalanceReportDialog,
    CostOfLabourReportDialog,
    RemittanceRecapReportDialog,
    T4ReconciliationReportDialog,
)

# Panels opened (and tiled) by default on first unlock, in display order. The
# converted panels open on demand from their domain menus or the Windows menu, so
# only the three glance panels populate the fresh workspace.
DEFAULT_PANEL_CLASSES: tuple[type[WorkspacePanel], ...] = (
    DashboardPanel,
    EmployeeRosterPanel,
    PayRunsPanel,
)

# The Windows menu, as ``(section title, ((panel_id, menu label), ...))`` rows —
# rendered with a separator between sections. Labels here are the menu wording;
# the sub-window caption comes from each panel's ``title()`` instead.
WINDOWS_MENU_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Home",
        (
            ("dashboard", "Dashboard"),
            ("roster", "Employee Roster"),
            ("payruns", "Pay Runs"),
        ),
    ),
    (
        "Remittances",
        (
            ("remittances", "Remittances (CRA)"),
            ("rq_remittances", "Quebec Remittances"),
        ),
    ),
    (
        "Year-End",
        (
            ("yearend_t4", "T4 Slips & XML"),
            ("t4a", "T4A Slips & XML"),
            ("roe", "Record of Employment"),
        ),
    ),
    (
        "Imports",
        (("import_batches", "Import Batches"),),
    ),
    (
        "Tools",
        (("tax_editions", "Tax Editions"),),
    ),
    (
        "Reports",
        (
            ("report_roster", "Employee Roster"),
            ("report_employee_detail", "Employee Detail"),
            ("report_register", "Payroll Register"),
            ("report_payroll_summary", "Payroll Summary"),
            ("report_payment_register", "Payment Register"),
            ("report_journal", "Payroll Journal"),
            ("report_general_ledger", "General Ledger"),
            ("report_trial_balance", "Trial Balance"),
            ("report_cost_of_labour", "Cost of Labour"),
            ("report_remittance_recap", "Remittance Recap"),
            ("report_t4_reconciliation", "T4 Reconciliation"),
        ),
    ),
)
