# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Revenu Québec RL-1 Sommaire (RLZ-1.S) fillable-PDF field map.

Maps a :class:`~payette.models.rl1.RL1Summary` (plus the employer identity, which
lives on the employer profile rather than the summary) to the AcroForm field
names of the official RQ **RLZ-1.S — Summary of Source Deductions and Employer
Contributions** fillable PDF (``RLZ-1.S-V(YYYY-MM)*.pdf``), for the fill renderer
(:mod:`payette.output.form_fill`). One instance (one summary — page 0 only).

The RLZ-1.S is a plain AcroForm (no XFA) with flat field names. Payette's current
scope fills only:

* **employer identity** — ``nom`` (name), ``adresse`` (address line, city folded
  in to keep one line), ``cp`` (postal code);
* **slip counts** — ``support2`` (line 2, number of RL slips filed online); line 1
  ``support1`` (filed on paper) is left blank (Payette files electronically);
* the **line-17 annual totals** — ``total17_1``…``total17_5`` (QPP, QPIP, Québec
  income tax, health services fund, and the grand total B+C+D+E), rendered through
  :func:`payette.output.form_fill.form_money` (the ``"<dollars> <cents>"`` format
  the RL-1 slip uses).

The **year** boxes (top-right, "Year YYYY") are pre-printed on the form edition —
there is **no fillable field** for them — so the year is not mapped (it prints
from the form/facsimile chrome). The per-remittance-period grid (lines 5-16,
``ligne5_*``…``ligne16_*``) and the employer **FSS / labour-standards / WSDRF**
contributions (which feed ``total17_4`` and the grid) depend on remittance-period
and sector rules Payette does not yet model, and are **deferred** (Quebec
remittances) — left blank / ``0`` here. The
identification fields ``neq``, ``no_ident1``/``no_ident3`` and the transmitter
number ``no_prod`` are likewise left blank. No amounts or tax logic here —
only the field plumbing; the totals come from the assembled summary.
"""

from __future__ import annotations

from payette.models.rl1 import RL1Summary
from payette.output.form_fill import form_money


def rlz_summary_instance(
    summary: RL1Summary,
    *,
    employer_name: str,
    employer_line1: str | None = None,
    employer_city: str | None = None,
    employer_postal: str | None = None,
) -> dict[str, str]:
    """Build the fill map for the RL-1 Sommaire (RLZ-1.S, one instance).

    Args:
        summary: The assembled RL-1 Sommaire totals for the tax year.
        employer_name: The employer/payer legal or operating name (field ``nom``).
        employer_line1: Employer street address line, if any (field ``adresse``).
        employer_city: Employer city/municipality, folded into ``adresse`` (the
            RLZ-1.S address is one line; there is no separate city field).
        employer_postal: Employer postal code, if any (field ``cp``).

    Returns:
        A ``{field_name: value}`` map for one filled RLZ-1.S page 0. The
        line-17 totals are:

        * ``total17_1`` — total QPP (employee + employer, base + QPP2);
        * ``total17_2`` — total QPIP (employee + employer);
        * ``total17_3`` — total Québec income tax;
        * ``total17_4`` — total FSS / health services fund (deferred, ``0``);
        * ``total17_5`` — grand total (``total17_1`` + … + ``total17_4``).
    """
    # Line-17 column totals (RLZ-1.S line 17: add lines 5-16 column by column).
    # QPP and QPP2 are employer-matched, so column B (QPP) totals employee +
    # employer for both the base and the second-additional (QPP2) contributions.
    qpp_total = (
        summary.qpp_employee + summary.qpp_employer + summary.qpp2_employee + summary.qpp2_employer
    )
    qpip_total = summary.qpip_employee + summary.qpip_employer
    quebec_income_tax = summary.total_quebec_income_tax
    # Column E (health services fund / FSS) is deferred (not yet modelled); it is
    # 0 here, so the grand total (column F = B + C + D + E) omits nothing real.
    health_services_fund = summary.health_services_fund
    grand_total = qpp_total + qpip_total + quebec_income_tax + health_services_fund

    out: dict[str, str] = {
        "nom": employer_name,
        # Line 2 — number of RL slips filed online (Payette files electronically).
        "support2": str(summary.slip_count),
        "total17_1": form_money(qpp_total),
        "total17_2": form_money(qpip_total),
        "total17_3": form_money(quebec_income_tax),
        "total17_4": form_money(health_services_fund),
        "total17_5": form_money(grand_total),
    }
    # Address folds line 1 and city onto the single ``adresse`` line; ``cp`` is the
    # separate postal-code field.
    address_parts = [part for part in (employer_line1, employer_city) if part]
    if address_parts:
        out["adresse"] = ", ".join(address_parts)
    if employer_postal:
        out["cp"] = employer_postal
    return out
