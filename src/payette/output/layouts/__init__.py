# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Value→field maps and layout constants for the official-slip outputs.

The government slips render through two paths that share a value→field map per
form: the **fill** path (:mod:`payette.output.form_fill`) writes the values into
the operator's official CRA/RQ fillable PDF, and the **facsimile** fallback
(:mod:`payette.output.facsimile_render`) coordinate-draws the form from a baked
``assets/facsimile/<form>.json`` layout and overlays the same values. The
per-form field maps live here, one module per form:

* :mod:`payette.output.layouts.t4_fill` — CRA T4 slip field map.
* :mod:`payette.output.layouts.t4sum_fill` — CRA T4 Summary (T4SUM) field map.
* :mod:`payette.output.layouts.rl1_fill` — Revenu Québec RL-1 slip field map.
* :mod:`payette.output.layouts.roe` — Service Canada ROE blocks.

These modules carry **no amounts and no tax logic** — only which
computed value goes in which field. The amounts come from the validated data
objects the renderers receive.
"""
