# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Quebec calculation engine — QPP/QPP2, QPIP, and Quebec provincial income tax.

Payette's **second calculation engine**. The federal + non-Quebec
provincial engine is the vendored T4127 core reached through
:mod:`payette.engine.interface`; Quebec needs a distinct engine because Quebec
levies its own provincial income tax and runs the Québec Pension Plan (QPP/QPP2)
and the Québec Parental Insurance Plan (QPIP) instead of CPP alone, none of which
the T4127 core computes.

This package is reached **only** through the boundary in
:mod:`payette.engine.interface`: :func:`interface.calculate`
dispatches a ``province == "QC"`` request here and maps the result back into the
Payette-owned :class:`~payette.engine.interface.DeductionResponse`. No module
outside :mod:`payette.engine` imports this package directly.

Data provenance (no invented tax logic)
-------------------------------------------------
* **QPP, QPP2, QPIP, Quebec EI** — read from the **CRA edition data**
  (``CraData.qpp`` / ``.qpip`` / ``.ei_qc``), i.e. the same edition-versioned
  T4127 CSV tables (8.3-8.8) the federal engine uses. Already sourced and
  edition-pinned; no separate download is needed.
* **Quebec provincial income tax** — the CRA does *not* publish Quebec provincial
  tax, so its parameters (brackets, constants K, personal-amount credit, the
  "deduction for workers") are transcribed from **Revenu Québec** guide
  *TP-1015.F-V* into :mod:`payette.engine.quebec.params`, edition-versioned by
  effective date parallel to :mod:`payette.engine.editions`. Every figure
  cites its TP-1015.F-V page.
* **Federal income tax for a Quebec employee** — the *federal* T4127 formula with
  the **16.5 % Quebec abatement** and the Quebec Factor K2 (QPP/Quebec-EI/QPIP
  credit); see :mod:`payette.engine.quebec.calculator`.
"""

from __future__ import annotations

from payette.engine.quebec.params import (
    QUEBEC_TAX_EDITIONS,
    QuebecTaxBracket,
    QuebecTaxParams,
    resolve_quebec_tax_params,
)

__all__ = [
    "QUEBEC_TAX_EDITIONS",
    "QuebecTaxBracket",
    "QuebecTaxParams",
    "resolve_quebec_tax_params",
]
