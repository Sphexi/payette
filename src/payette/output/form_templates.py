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
operator can keep the agency's own filename, e.g. ``t4-fill-25e.pdf``). When no
template is found the resolver returns ``None`` and the caller renders the
facsimile instead — the app never hard-fails on a missing template.
"""

from __future__ import annotations

from pathlib import Path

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


def _match_in(directory: Path, patterns: tuple[str, ...]) -> Path | None:
    """Return the first file in ``directory`` matching any glob (case-insensitive)."""
    if not directory.is_dir():
        return None
    existing = sorted(p for p in directory.iterdir() if p.is_file())
    lowered = [(p, p.name.lower()) for p in existing]
    for pattern in patterns:
        for path, name in lowered:
            if Path(name).match(pattern):
                return path
    return None


def resolve_template(form: str, *, templates_dir: Path | str | None = None) -> Path | None:
    """Locate the operator-supplied fillable blank for ``form``.

    Args:
        form: One of :data:`FORM_T4`, :data:`FORM_T4_SUMMARY`, :data:`FORM_RL1`,
            :data:`FORM_RL1_SUMMARY`.
        templates_dir: The operator's templates folder (from app settings); when
            ``None`` the default :func:`payette.paths.form_templates_dir` is used.

    Returns:
        The matching blank PDF path, or ``None`` when no template is found (the
        caller then renders the facsimile fallback).

    Raises:
        KeyError: If ``form`` is not a supported form key.
    """
    patterns = _PATTERNS[form]
    operator_dir = Path(templates_dir) if templates_dir else form_templates_dir()
    for directory in (operator_dir, bundled_form_templates_dir()):
        match = _match_in(directory, patterns)
        if match is not None:
            return match
    return None
