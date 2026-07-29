# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Revenu Québec RL-1 fillable-PDF field map.

Maps a :class:`~payette.models.rl1.RL1Slip` (plus the employer identity, which
lives on the employer profile rather than the slip) to the AcroForm field names
of the official RQ **RL-1 fillable** PDF (``RL-1(YYYY-MM)*.pdf``), for the fill
renderer (:mod:`payette.output.form_fill`). One instance per Quebec employee.

The RL-1 is a plain AcroForm (no XFA) with flat field names: ``nas`` (SIN),
``caseA``…``caseW`` (boxes A—W), ``nom1``/``prenom1``/``rue1``/``ville1``/
``province1``/``cp1`` (recipient), ``nom2``/``rue2``/``ville2``/``province2``/
``cp2`` (employer/payer), and ``codeReleve`` (slip type R/A/D). A ``rep_`` mirror
of the boxes fills the second copy. No amounts/tax logic here. Money renders
through :func:`payette.output.form_fill.form_money` (the RQ field applies its own
Québec comma-decimal formatting on top).
"""

from __future__ import annotations

from payette.models.rl1 import RL1Slip
from payette.output.form_fill import form_money

# RL-1 box field name → RL1Slip money attribute (copy 1). The ``rep_`` copy uses
# the same names prefixed ``rep_``.
_BOXES: dict[str, str] = {
    "caseA": "box_a_employment_income",
    "caseB-A": "box_ba_qpp_contribution",
    "caseB-B": "box_bb_qpp2_contribution",
    "caseC": "box_c_ei_premium",
    "caseD": "box_d_rpp_contribution",
    "caseE": "box_e_quebec_income_tax",
    "caseF": "box_f_union_dues",
    "caseG": "box_g_qpp_pensionable_salary",
    "caseH": "box_h_qpip_premium",
    "caseI": "box_i_qpip_eligible_salary",
    "caseN": "box_n_charitable_donations",
    "caseV": "box_v_meals_lodging",
    "caseW": "box_w_motor_vehicle",
}


def rl1_instance(
    slip: RL1Slip,
    *,
    employer_name: str,
    employer_line1: str | None = None,
    employer_city: str | None = None,
    employer_province: str | None = None,
    employer_postal: str | None = None,
) -> dict[str, str]:
    """Build the fill map for one Quebec employee's RL-1 (both copies).

    Args:
        slip: The validated RL-1 slip (recipient identity + boxes A—W).
        employer_name: The employer/payer legal or operating name (box "nom2").
        employer_line1: Employer street address line, if any.
        employer_city: Employer city/municipality, if any.
        employer_province: Employer province code, if any.
        employer_postal: Employer postal code, if any.

    Returns:
        A ``{field_name: value}`` map for one filled RL-1 (copy 1 + ``rep_`` copy).
    """
    # The RL-1 ``nas`` field is a 9-cell comb — the raw nine digits, not spaced.
    out: dict[str, str] = {
        "nas": slip.sin,
        "codeReleve": slip.slip_type_code,
        "nom1": slip.last_name,
        "nom2": employer_name,
    }
    if slip.first_name:
        out["prenom1"] = slip.first_name
    if slip.address_line1:
        out["rue1"] = slip.address_line1
    if slip.city:
        out["ville1"] = slip.city
    if slip.province_code:
        out["province1"] = slip.province_code
    if slip.postal_code:
        out["cp1"] = slip.postal_code
    if employer_line1:
        out["rue2"] = employer_line1
    if employer_city:
        out["ville2"] = employer_city
    if employer_province:
        out["province2"] = employer_province
    if employer_postal:
        out["cp2"] = employer_postal

    for field, attr in _BOXES.items():
        value = form_money(getattr(slip, attr))
        out[field] = value
        out[f"rep_{field}"] = value
    # Mirror recipient SIN + slip type onto the second copy.
    out["rep_nas"] = out["nas"]
    out["rep_codeReleve"] = slip.slip_type_code
    return out
