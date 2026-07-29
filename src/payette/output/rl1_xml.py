# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""RL-1 (Relevé 1) electronic-filing XML serialization.

Serializes a tax year's RL-1 slips and the RL-1 Sommaire to XML for filing with
**Revenu Québec**. The app only writes the file; the operator uploads it — no
submission, no money movement.

⚠️ PROVISIONAL ELEMENT NAMES — MUST be replaced before real filing ⚠️
---------------------------------------------------------------------
Unlike the CRA T4 XML (whose schema is publicly vendored), **Revenu Québec's
RL-1 XML XSD and its element/tag names are registration-gated**: they are
distributed only to registered software partners (form **SW-10-V**, via *My
Account for Partners*). They are **not public**, so the element names emitted
here are **PROVISIONAL** — they are derived from the RL-1 box letters
(``rl1_box_a``, ``rl1_box_ba`` …) and are **deliberately not authoritative**.
Before any RL-1 is filed for real, these tag names MUST be reconciled against
the official Revenu Québec RL-1 XML technical specification and the ``.xsd``
obtained via SW-10-V registration.

This mirrors exactly how the ROE XML (:mod:`payette.output.roe_xml`) handles its
not-yet-vendored, login-gated Service Canada schema: the file is well-formed and
structurally faithful but is **not** yet XSD-validated against an authoritative
schema. The acceptance-gate test skips until an ``.xsd`` is available.

Schema-faithful value discipline
--------------------------------
The value objects (:class:`~payette.models.rl1.RL1Slip` /
:class:`~payette.models.rl1.RL1Summary`) enforce the RQ simple-type patterns at
construction (SIN nine digits, non-negative amounts). Optional boxes are emitted
only when non-zero; boxes **G** and **I** are always emitted (``0.00`` when nil),
matching RL-1.G's "always complete these boxes" rule.

The SIN legitimately appears on the RL-1 slip — the RL-1 is one of the artifacts
it belongs on. Banking details never appear.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from pydantic import BaseModel, ConfigDict, model_validator

from payette.models.rl1 import RL1Slip, RL1Summary
from payette.output.xml_common import (
    XmlSerializationError,
    amt_opt,
    build_address_block,
    fmt_amount,
    serialize_tree,
    sub,
    sub_opt,
)


class RL1XmlError(XmlSerializationError):
    """Base class for RL-1 XML serialization errors."""


def _fmt_amount(value: Decimal) -> str:
    """Format an RL-1 amount as a two-decimal, period-separated string (``123.45``).

    Thin wrapper over :func:`payette.output.xml_common.fmt_amount` that raises the
    RL-1-specific :class:`RL1XmlError` on a negative amount (RQ, like the CRA,
    forbids negatives on the slip).
    """
    return fmt_amount(value, RL1XmlError)


def _amt_opt(parent: ET.Element, tag: str, value: Decimal) -> None:
    """Append an RL-1 amount element only when non-zero (optional-box omit rule)."""
    amt_opt(parent, tag, value, RL1XmlError)


class RL1Return(BaseModel):
    """A complete RL-1 submission: the slips and the Sommaire. Frozen.

    Assembled by :mod:`payette.output.rl1` from the stored Quebec T4 slip and
    pay-line data and serialized by this module. A submission carries at least one
    RL-1 slip.

    Attributes:
        slips: The tax year's RL-1 slips (one per Quebec employee).
        summary: The RL-1 Sommaire totalling the slips.
    """

    model_config = ConfigDict(frozen=True)

    slips: list[RL1Slip]
    summary: RL1Summary

    @model_validator(mode="after")
    def _has_slips(self) -> RL1Return:
        if not self.slips:
            raise RL1XmlError("an RL-1 submission needs at least one slip")
        return self


def _build_slip(parent: ET.Element, slip: RL1Slip) -> None:
    """Build one ``<RL1Slip>`` element (PROVISIONAL tag names — see module docstring)."""
    node = ET.SubElement(parent, "RL1Slip")

    # Slip type / identity. PROVISIONAL tags.
    sub(node, "rl1_slip_type_cd", slip.slip_type_code)
    name = ET.SubElement(node, "RL1_EMPE_NM")
    sub(name, "snm", slip.last_name)
    sub_opt(name, "gvn_nm", slip.first_name)
    build_address_block(
        node,
        "RL1_EMPE_ADDR",
        line1=slip.address_line1,
        line2=slip.address_line2,
        city=slip.city,
        province_code=slip.province_code,
        country_code=slip.country_code,
        postal_code=slip.postal_code,
    )
    # The SIN belongs on the RL-1. PROVISIONAL tag.
    sub(node, "rl1_sin", slip.sin)

    # Box amounts. PROVISIONAL tags derived from the RL-1 box letters. Optional
    # boxes are emitted only when non-zero; boxes G and I are ALWAYS emitted
    # (0.00 when nil) per RL-1.G.
    amt = ET.SubElement(node, "RL1_AMT")
    _amt_opt(amt, "rl1_box_a", slip.box_a_employment_income)
    _amt_opt(amt, "rl1_box_ba", slip.box_ba_qpp_contribution)
    _amt_opt(amt, "rl1_box_bb", slip.box_bb_qpp2_contribution)
    _amt_opt(amt, "rl1_box_c", slip.box_c_ei_premium)
    _amt_opt(amt, "rl1_box_d", slip.box_d_rpp_contribution)
    _amt_opt(amt, "rl1_box_e", slip.box_e_quebec_income_tax)
    _amt_opt(amt, "rl1_box_f", slip.box_f_union_dues)
    # Box G — pensionable salary under the QPP: always completed (RL-1.G).
    sub(amt, "rl1_box_g", _fmt_amount(slip.box_g_qpp_pensionable_salary))
    _amt_opt(amt, "rl1_box_h", slip.box_h_qpip_premium)
    # Box I — eligible salary under the QPIP: always completed (RL-1.G).
    sub(amt, "rl1_box_i", _fmt_amount(slip.box_i_qpip_eligible_salary))
    _amt_opt(amt, "rl1_box_n", slip.box_n_charitable_donations)
    _amt_opt(amt, "rl1_box_v", slip.box_v_meals_lodging)
    _amt_opt(amt, "rl1_box_w", slip.box_w_motor_vehicle)


def _build_summary(parent: ET.Element, summary: RL1Summary) -> None:
    """Build the ``<RL1Summary>`` element (RLZ-1.S; PROVISIONAL tag names)."""
    node = ET.SubElement(parent, "RL1Summary")
    sub(node, "rlz_tx_yr", str(summary.tax_year))
    sub(node, "rlz_slp_cnt", str(summary.slip_count))

    tamt = ET.SubElement(node, "RLZ_TAMT")
    _amt_opt(tamt, "rlz_tot_qc_itx", summary.total_quebec_income_tax)
    _amt_opt(tamt, "rlz_tot_qpp_empe", summary.qpp_employee)
    _amt_opt(tamt, "rlz_tot_qpp_empr", summary.qpp_employer)
    _amt_opt(tamt, "rlz_tot_qpp2_empe", summary.qpp2_employee)
    _amt_opt(tamt, "rlz_tot_qpp2_empr", summary.qpp2_employer)
    _amt_opt(tamt, "rlz_tot_qpip_empe", summary.qpip_employee)
    _amt_opt(tamt, "rlz_tot_qpip_empr", summary.qpip_employer)
    # FSS / labour-standards / WSDRF employer contributions are DEFERRED
    # (Quebec remittances); they are held at 0 and omitted here.
    _amt_opt(tamt, "rlz_tot_fss", summary.health_services_fund)
    _amt_opt(tamt, "rlz_tot_lbr_std", summary.labour_standards_contribution)
    _amt_opt(tamt, "rlz_tot_wsdrf", summary.wsdrf_contribution)


def _build_root(return_data: RL1Return) -> ET.Element:
    """Build the ``<RL1Submission>`` root element (PROVISIONAL name)."""
    if not return_data.slips:
        raise RL1XmlError("an RL-1 submission needs at least one slip")
    root = ET.Element("RL1Submission")
    for slip in return_data.slips:
        _build_slip(root, slip)
    _build_summary(root, return_data.summary)
    return root


def build_rl1_xml(return_data: RL1Return) -> ET.ElementTree:
    """Build the RL-1 submission XML tree.

    Args:
        return_data: The assembled, validated RL-1 submission data.

    Returns:
        An :class:`xml.etree.ElementTree.ElementTree` rooted at ``<RL1Submission>``.
    """
    return ET.ElementTree(_build_root(return_data))


def rl1_xml_string(return_data: RL1Return) -> bytes:
    """Return the RL-1 submission serialized to UTF-8 XML bytes (with declaration)."""
    return serialize_tree(_build_root(return_data))


def render_rl1_xml(return_data: RL1Return, out_path: Path | str) -> Path:
    """Write the RL-1 submission XML to ``out_path`` and return the path.

    Args:
        return_data: The assembled, validated RL-1 submission data.
        out_path: Destination ``.xml`` path (parent directory must exist).

    Returns:
        The written path.
    """
    target = Path(out_path)
    target.write_bytes(rl1_xml_string(return_data))
    return target
