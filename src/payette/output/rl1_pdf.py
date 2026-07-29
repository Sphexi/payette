# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""RL-1 (Relevé 1) slip facsimile rendering — coordinate-drawn.

Renders the human/employee copy of Quebec's **RL-1 — Revenus d'emploi et
revenus divers** slip as a **faithful facsimile** of the Revenu Québec form. The
facsimile is **coordinate-drawn** (:mod:`payette.output.facsimile_render`):
the RQ form's chrome and labels are baked into ``assets/facsimile/rl1.json`` and
the computed values are overlaid at the form's field rectangles via the SAME
value→field map the fill path consumes
(:func:`payette.output.layouts.rl1_fill.rl1_instance`), so the facsimile and the
filled real form carry identical figures.

This is the **fallback** the year-end RL-1 generator (:mod:`payette.output.rl1`)
uses when the operator has not supplied the official RQ fillable PDF. The XML
remains the (provisional) legal filing and is **frozen** — this module never
imports, calls, or modifies :mod:`payette.output.rl1_xml`. The operator uploads
the RL-1 XML to Revenu Québec and hands these PDF copies out.

Design is pure (no DB, no Qt, no logging); money is :class:`~decimal.Decimal`.
The SIN legitimately appears on the RL-1; banking details never do.
"""

from __future__ import annotations

from pathlib import Path

from payette.output.facsimile_render import load_layout, render_facsimile
from payette.output.layouts.rl1_fill import rl1_instance
from payette.output.rl1_xml import RL1Return


def render_rl1_pdf(
    return_data: RL1Return,
    out_path: Path | str,
    *,
    employer_name: str = "",
    employer_line1: str | None = None,
    employer_city: str | None = None,
    employer_province: str | None = None,
    employer_postal: str | None = None,
) -> Path:
    """Render a year's RL-1 slips to one PDF, one page per slip (facsimile).

    One page per RL-1 slip (one per Quebec employee). Consumes the assembled
    :class:`RL1Return` — the same object the RL-1 XML builder consumes — and the
    shared fill map (:func:`payette.output.layouts.rl1_fill.rl1_instance`), so
    nothing is recomputed. The employer identity lives on the employer
    profile (not the slip), so it is passed in for the RL-1 payer boxes.

    Args:
        return_data: The assembled, validated RL-1 submission (slips + Sommaire).
        out_path: Destination PDF path (parent directory must exist).
        employer_name: The employer/payer legal or operating name.
        employer_line1: Employer street address line, if any.
        employer_city: Employer city/municipality, if any.
        employer_province: Employer province code, if any.
        employer_postal: Employer postal code, if any.

    Returns:
        The written PDF path.

    Raises:
        ValueError: If the submission has no slips (nothing to render).
    """
    if not return_data.slips:
        raise ValueError("No RL-1 slips to render")

    return render_facsimile(
        load_layout("rl1"),
        [
            rl1_instance(
                slip,
                employer_name=employer_name,
                employer_line1=employer_line1,
                employer_city=employer_city,
                employer_province=employer_province,
                employer_postal=employer_postal,
            )
            for slip in return_data.slips
        ],
        out_path,
    )
