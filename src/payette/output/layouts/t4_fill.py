# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CRA T4 fillable-PDF field map.

Maps a validated :class:`~payette.output.t4.T4SlipData` to the AcroForm field
names of the official CRA **T4 fillable** PDF (``t4-fill-*.pdf``), for the fill
renderer (:mod:`payette.output.form_fill`). No amounts or tax logic here —
only which computed value goes in which field, and the field-name plumbing.

The T4 fillable's page 1 carries **two identical slips** (``Slip1`` top, ``Slip2``
bottom) — the employee's two copies of *their* slip (not two employees). So one
template instance is filled per employee, with the same values written to both
slips; page 2 is the CRA instructions/back. Field leaves are always prefixed
``Slip1`` even inside the ``Slip2`` container (an XFA artifact of the form).

Box 28 (exempt) is a checkbox whose on-state is ``/1``; box 45 (dental) is a
choice field whose option export values are ``"1"``-``"5"`` (``"6"`` = blank).
Money renders through :func:`payette.output.form_fill.form_money`.
"""

from __future__ import annotations

from payette.formatting import format_sin
from payette.output.form_fill import form_money
from payette.output.t4 import T4SlipData

# Slip containers on page 1 — the employee's two identical copies.
_SLIPS = ("Slip1", "Slip2")

# Box container → T4SlipData money attribute. Federal (CPP) and Quebec (QPP/QPIP)
# boxes are both listed; the province selects which are emitted.
_MONEY_BOXES: dict[str, str] = {
    "Box14": "box_14_employment_income",
    "Box16": "box_16_employee_cpp",
    "Box16A": "box_16a_employee_cpp2",
    "Box17": "box_17_employee_qpp",
    "Box17A": "box_17a_employee_qpp2",
    "Box18": "box_18_employee_ei",
    "Box20": "box_20_rpp",
    "Box22": "box_22_income_tax",
    "Box24": "box_24_ei_insurable",
    "Box26": "box_26_cpp_pensionable",
    "Box44": "box_44_union_dues",
    "Box46": "box_46_charitable_donations",
    "Box52": "box_52_pension_adjustment",
    "Box55": "box_55_qpip_premiums",
    "Box56": "box_56_qpip_insurable",
}
_FEDERAL_ONLY = {"Box16", "Box16A"}
_QUEBEC_ONLY = {"Box17", "Box17A", "Box55", "Box56"}

# T4 box 28 checkbox on-state (from the form's widget appearance dictionary).
_CHECK_ON = "/1"


def _leaf(slip: str, *containers: str) -> str:
    """Build a fully-qualified T4 field name under a slip container.

    All leaves use the ``Slip1`` prefix regardless of the slip container (an XFA
    quirk), so the caller passes container segments ending in the ``Slip1…`` leaf.
    """
    parts = ".".join(f"{c}[0]" for c in containers)
    return f"form1[0].Page1[0].{slip}[0].{parts}"


def _slip_values(slip: str, data: T4SlipData) -> dict[str, str]:
    """Build the field→value map for one slip copy of ``data``."""
    quebec = data.province_of_employment == "QC"
    out: dict[str, str] = {
        _leaf(slip, "EmployersName", "Slip1EmployersName"): data.employer_name,
        _leaf(slip, "Year", "Slip1Year"): str(data.tax_year),
        _leaf(slip, "Box12", "Slip1Box12"): format_sin(data.employee_sin),
        _leaf(slip, "Box10", "Slip1Box10"): data.province_of_employment,
        _leaf(slip, "Employee", "LastName", "Slip1LastName"): data.employee_last_name,
        _leaf(slip, "Employee", "FirstName", "Slip1FirstName"): data.employee_first_name,
        _leaf(slip, "Employee", "Slip1Address"): "\n".join(data.employee_address_lines),
    }
    if data.employer_account:
        out[_leaf(slip, "EmployersAccount", "Slip1Box54")] = data.employer_account

    for container, attr in _MONEY_BOXES.items():
        if container in _FEDERAL_ONLY and quebec:
            continue
        if container in _QUEBEC_ONLY and not quebec:
            continue
        out[_leaf(slip, container, f"Slip1{container}")] = form_money(getattr(data, attr))

    if data.box_50_rpp_dpsp_registration_number:
        out[_leaf(slip, "Box50", "Slip1Box50")] = data.box_50_rpp_dpsp_registration_number
    if data.employment_code is not None:
        out[_leaf(slip, "Box29", "Slip1Box29")] = str(data.employment_code)
    if data.dental_benefit_code is not None:
        out[_leaf(slip, "Box45", "DropDownList")] = str(data.dental_benefit_code)

    # Box 28 exempt checkboxes (on-state /1); only the checked ones are emitted.
    if data.box_28_cpp_exempt:
        out[_leaf(slip, "Box28", "CPP_CheckBox", "Slip1CPP")] = _CHECK_ON
    if data.box_28_ei_exempt:
        out[_leaf(slip, "Box28", "EI_CheckBox", "Slip1EI")] = _CHECK_ON

    # Other Information: up to six code/amount pairs, under the OtherInformation
    # container. The code box is a choice field (option export values are the box
    # numbers); the amount box is text.
    for index, info in enumerate(data.other_information[:6], start=1):
        out[_leaf(slip, "OtherInformation", f"Box{index}", f"Slip1Box{index}")] = str(info.code)
        out[_leaf(slip, "OtherInformation", f"Amount{index}", f"Slip1Amount{index}")] = form_money(
            info.amount
        )

    return out


def t4_instance(data: T4SlipData) -> dict[str, str]:
    """Build the fill map for one employee's T4 (both copy slips on page 1).

    Args:
        data: The validated per-employee T4 slip data.

    Returns:
        A ``{field_name: value}`` map covering both identical slips — one template
        instance for :func:`payette.output.form_fill.render_filled`.
    """
    values: dict[str, str] = {}
    for slip in _SLIPS:
        values.update(_slip_values(slip, data))
    return values
