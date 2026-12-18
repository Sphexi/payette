# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Qt table/list/preview views for Payette.

Read-oriented widgets that present collections of records: the employee list
view, pay-run, remittance, and report views.
"""

from __future__ import annotations

from payette.ui.views.employee_list import EmployeeListDialog
from payette.ui.views.remittance_view import RemittanceView
from payette.ui.views.roe_view import RoeView
from payette.ui.views.rq_remittance_view import RqRemittanceView
from payette.ui.views.t4a_view import T4AView
from payette.ui.views.tax_editions_view import TaxEditionsView
from payette.ui.views.yearend_view import YearEndView

__all__ = [
    "EmployeeListDialog",
    "RemittanceView",
    "RoeView",
    "RqRemittanceView",
    "T4AView",
    "TaxEditionsView",
    "YearEndView",
]
