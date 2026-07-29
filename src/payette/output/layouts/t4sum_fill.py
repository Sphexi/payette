# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CRA T4 Summary (T4SUM) fillable-PDF field map.

Maps a validated :class:`~payette.output.t4.T4SummaryData` to the AcroForm field
names of the official CRA **T4 Summary fillable** PDF (``t4sum-fill-*.pdf``), for
the fill renderer (:mod:`payette.output.form_fill`). One instance (one summary).
No amounts or tax logic here — only the field plumbing. Money renders through
:func:`payette.output.form_fill.form_money`; line 88 is a slip **count** (an
integer, not money). The proprietor SIN lines (74/75) carry the unincorporated
employer's SIN(s).
"""

from __future__ import annotations

from payette.output.form_fill import form_money
from payette.output.t4 import T4SummaryData

_LEFT = "form1[0].Page1[0].Border[0].LeftFields[0]"
_MID = "form1[0].Page1[0].Border[0].MiddleFields[0]"
_INFO = "form1[0].Page1[0].Border[0].EmployerInfo[0]"
_SIN = "form1[0].Page1[0].Border[0].SIN[0]"

# Summary line container → T4SummaryData money attribute. Line 88 (slip count) is
# handled separately as an integer.
_MONEY_LINES: dict[str, str] = {
    f"{_LEFT}.Line14[0].Box14[0]": "total_employment_income",
    f"{_LEFT}.Line20[0].Box20[0]": "total_rpp",
    f"{_LEFT}.Line52[0].Box52[0]": "total_pension_adjustment",
    f"{_MID}.Line16[0].Box16[0]": "total_employee_cpp",
    f"{_MID}.Line16A[0].Box16A[0]": "total_employee_cpp2",
    f"{_MID}.Line27[0].Box27[0]": "employer_cpp",
    f"{_MID}.Line27A[0].Box27A[0]": "employer_cpp2",
    f"{_MID}.Line18[0].Box18[0]": "total_employee_ei",
    f"{_MID}.Line19[0].Box19[0]": "employer_ei",
    f"{_MID}.Line22[0].Box22[0]": "total_income_tax",
    f"{_MID}.Line80[0].Box80[0]": "total_reported_deductions",
}


def t4_summary_instance(data: T4SummaryData) -> dict[str, str]:
    """Build the fill map for the T4 Summary (one instance).

    Args:
        data: The validated, assembled T4 Summary totals.

    Returns:
        A ``{field_name: value}`` map for one filled T4SUM copy.
    """
    out: dict[str, str] = {
        f"{_INFO}.EmployerName[0]": data.employer_name,
        f"{_LEFT}.Line88[0].Box88[0]": str(data.slip_count),
    }
    if data.employer_account:
        out[f"{_INFO}.EmployerAccount[0]"] = data.employer_account
    for field, attr in _MONEY_LINES.items():
        out[field] = form_money(getattr(data, attr))
    # Proprietor/partner SIN(s) for an unincorporated employer (lines 74/75).
    # These are 9-cell comb fields — the raw nine digits, not spaced.
    if data.proprietor_sins:
        out[f"{_SIN}.Box74[0].Box74[0]"] = data.proprietor_sins[0]
    if len(data.proprietor_sins) > 1:
        out[f"{_SIN}.Box75[0].Box74[0]"] = data.proprietor_sins[1]
    return out
