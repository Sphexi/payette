# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Report views: the read-only reporting panels and export picker.

The eleven report panels share one presentation
seam — the backend assembles each report into a
:class:`~payette.output.reports.ReportTable`, and these panels render it in a
:class:`~PySide6.QtWidgets.QTableView` and export the same table through the
uniform picker (PDF / CSV / XLSX / IIF). They are modeless MDI
workspace panels rather than modal dialogs.
"""

from __future__ import annotations

from payette.ui.views.reports.report_views import (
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

__all__ = [
    "CostOfLabourReportDialog",
    "EmployeeDetailReportDialog",
    "GeneralLedgerReportDialog",
    "JournalReportDialog",
    "PaymentRegisterReportDialog",
    "PayrollSummaryReportDialog",
    "RegisterReportDialog",
    "RemittanceRecapReportDialog",
    "RosterReportDialog",
    "T4ReconciliationReportDialog",
    "TrialBalanceReportDialog",
]
