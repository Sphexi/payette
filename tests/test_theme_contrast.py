"""WCAG contrast guard for the curated themes.

Every theme's functional tokens (``error``, ``hint``, ``accent``) must stay
legible on the two surfaces the dashboard and report views render them on — the
``base`` and the group-row shading (``group_row_bg``) — at the WCAG 2.1 AA
threshold for large text / UI components (3:1). The dashboard shows these as tile
labels, status text, and group-row headers (not body-size), so 3:1 is the right
bar. This guard keeps a new or edited theme from shipping an illegible token.
"""

from __future__ import annotations

import pytest

from payette.ui.theme import _THEME_LIST, Theme, contrast_ratio

# WCAG 2.1 AA minimum contrast ratio for large text and UI components.
_MIN_RATIO = 3.0

_TOKENS = ("error", "hint", "accent")
_SURFACES = ("base", "group_row_bg")


@pytest.mark.parametrize("theme", _THEME_LIST, ids=lambda t: t.name)
def test_theme_functional_tokens_meet_contrast(theme: Theme) -> None:
    """Each theme's error/hint/accent clears 3:1 on the base and group-row surfaces."""
    for token in _TOKENS:
        foreground = getattr(theme, token)
        for surface in _SURFACES:
            background = getattr(theme, surface)
            ratio = contrast_ratio(foreground, background)
            assert ratio >= _MIN_RATIO, (
                f"{theme.name}: {token} ({foreground}) on {surface} ({background}) is "
                f"{ratio:.2f}:1, below the {_MIN_RATIO}:1 guard"
            )


def test_contrast_ratio_known_values() -> None:
    """Sanity-check the WCAG formula: 21:1 for black-on-white, 1:1 for identical."""
    assert round(contrast_ratio("#000000", "#ffffff"), 1) == 21.0
    assert contrast_ratio("#808080", "#808080") == 1.0
