# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Combinatorial engine-validation harness — DEV/VALIDATION ONLY, never shipped.

Runs thousands of per-period deduction cases through the calculation boundary
(:func:`payette.engine.interface.calculate`) across every province, pay period,
income band (crossing the CPP/EI/CPP2 caps and the BPAF band), claim code, and a
range of withholdings/exemptions, and checks each result three ways:

* **Invariants** — properties that must hold for *every* result regardless of
  province (non-negativity, whole-cent rounding, total-of-components consistency,
  annual-cap ceilings). No oracle needed, so this covers all 13 jurisdictions.
* **Independent oracle (Ontario)** — a deliberately separate reimplementation of
  the T4127/Ontario math (:mod:`tests.support.independent_t4127`) is compared
  penny-for-penny for the Ontario + federal path (the hardest provincial path).
* **CRA PDOC (sampled)** — an optional live Selenium cross-check of a small
  representative sample against the CRA's own calculator, cached to a golden file
  so ordinary runs stay offline (:mod:`tools.pdoc_validate.pdoc_harness`).

It is a local developer tool (not part of CI): run it after any change to the
engine or the tax-config residue. It needs the real CRA edition CSVs on disk,
which are Crown copyright and never committed. See ``tools/engine_matrix/README.md``.
"""
