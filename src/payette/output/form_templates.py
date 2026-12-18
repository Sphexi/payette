# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Resolve operator-supplied fillable government-form templates.

The fill renderer (:mod:`payette.output.form_fill`) imposes computed values on the
**real** CRA / Revenu Québec fillable PDFs. Those blanks are **Crown copyright and
operator-supplied** — never bundled or committed. This module locates the blank
for a given form by searching, in order:

1. The operator's writable templates folder — app-settings
   ``form_templates_dir`` if set, else :func:`payette.paths.form_templates_dir`
   (``%APPDATA%\\Payette\\form_templates``). Where the operator drops the forms.
2. The optional bundled templates folder
   (:func:`payette.paths.bundled_form_templates_dir`) — empty/gitignored in the
   public repo; a private self-contained build may populate it.

Files are matched case-insensitively by a per-form filename pattern (so the
operator can keep the agency's own filename, e.g. ``t4-fill-26e.pdf``). A blank is
chosen for the **tax year being filed**: a ``<year>/`` subfolder first, then a file
whose agency year code matches (CRA ``-26e`` → 2026, Revenu Québec ``(2026-10)`` →
2026), then a file with no year code. A blank coded for another year is never
used. When no template is found the resolver returns ``None`` and the caller
renders the facsimile instead — the app never hard-fails on a missing template.
"""

from __future__ import annotations

import re
from pathlib import Path

from payette.logging import get_logger
from payette.paths import bundled_form_templates_dir, form_templates_dir

# Supported fillable forms and the case-insensitive filename globs that identify
# each agency blank. Ordered/anchored so the T4 pattern does not swallow the T4
# Summary (``t4sum``) blank.
FORM_T4 = "t4"
FORM_T4_SUMMARY = "t4sum"
FORM_RL1 = "rl1"
FORM_RL1_SUMMARY = "rl1_summary"

_PATTERNS: dict[str, tuple[str, ...]] = {
    FORM_T4_SUMMARY: ("t4sum*.pdf", "*t4sum*.pdf", "t4-sum*.pdf"),
    FORM_T4: ("t4-fill*.pdf", "t4fill*.pdf", "t4 *.pdf", "t4.pdf"),
    # The RLZ-1.S (RL-1 Sommaire) is anchored on ``rlz`` so it never collides with
    # the RL-1 slip's ``rl-1*`` / ``rl1*`` patterns below (an ``rlz-1…`` name has a
    # ``z`` where the RL-1 slip patterns require ``-`` or ``1``).
    FORM_RL1_SUMMARY: ("rlz-1*.pdf", "rlz1*.pdf", "rlz*.pdf"),
    FORM_RL1: ("rl-1*.pdf", "rl1*.pdf", "releve*1*.pdf"),
}


_logger = get_logger("payette.output.form_templates")

_CRA_YEAR_CODE = re.compile(r"-(\d{2})[ef]\.pdf$")
_RQ_YEAR_CODE = re.compile(r"\((\d{4})-\d{2}\)")


def template_year(name: str) -> int | None:
    """Return the tax year an agency blank's filename carries, or ``None``."""
    lowered = name.lower()
    rq = _RQ_YEAR_CODE.search(lowered)
    if rq is not None:
        return int(rq.group(1))
    cra = _CRA_YEAR_CODE.search(lowered)
    if cra is not None:
        return 2000 + int(cra.group(1))
    return None


def _matches(directory: Path, patterns: tuple[str, ...]) -> list[Path]:
    """Return files in ``directory`` matching any glob (case-insensitive), in pattern order."""
    if not directory.is_dir():
        return []
    lowered = [(p, p.name.lower()) for p in sorted(directory.iterdir()) if p.is_file()]
    found: list[Path] = []
    for pattern in patterns:
        for path, name in lowered:
            if Path(name).match(pattern) and path not in found:
                found.append(path)
    return found


def _match_for_year(directory: Path, patterns: tuple[str, ...], tax_year: int) -> Path | None:
    year_folder = _matches(directory / str(tax_year), patterns)
    if year_folder:
        return year_folder[0]
    candidates = _matches(directory, patterns)
    for path in candidates:
        if template_year(path.name) == tax_year:
            return path
    for path in candidates:
        if template_year(path.name) is None:
            return path
    if candidates:
        _logger.info(
            "form_template_other_year_skipped",
            tax_year=tax_year,
            files=[p.name for p in candidates],
        )
    return None


def resolve_template(
    form: str, *, tax_year: int, templates_dir: Path | str | None = None
) -> Path | None:
    """Locate the operator-supplied fillable blank for ``form`` and ``tax_year``.

    Args:
        form: One of :data:`FORM_T4`, :data:`FORM_T4_SUMMARY`, :data:`FORM_RL1`,
            :data:`FORM_RL1_SUMMARY`.
        tax_year: The tax year the slips report.
        templates_dir: The operator's templates folder (from app settings); when
            ``None`` the default :func:`payette.paths.form_templates_dir` is used.

    Returns:
        The matching blank PDF path, or ``None`` when no template for ``tax_year``
        is found (the caller then renders the facsimile fallback).

    Raises:
        KeyError: If ``form`` is not a supported form key.
    """
    patterns = _PATTERNS[form]
    operator_dir = Path(templates_dir) if templates_dir else form_templates_dir()
    for directory in (operator_dir, bundled_form_templates_dir()):
        match = _match_for_year(directory, patterns, tax_year)
        if match is not None:
            return match
    return None
