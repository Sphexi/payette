# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Panel and application icons for the workspace.

Payette's icons are vendored as **SVG** silhouettes under
``src/payette/assets/icons`` (bundled into ``payette.exe`` via ``payette.spec``
``datas``). SVG keeps them crisp at any fractional-DPI scale — the whole point of
the custom title-bar treatment.

Every icon is rendered here with :class:`~PySide6.QtSvg.QSvgRenderer` painting into
a transparent :class:`~PySide6.QtGui.QImage`, then wrapped in a
:class:`~PySide6.QtGui.QIcon`. We deliberately never hand an ``.svg`` *path* to
``QIcon`` directly: that relies on the optional ``qsvgicon`` icon-engine plugin,
whereas importing :class:`QSvgRenderer` guarantees the ``QtSvg`` module is bundled,
so this path resolves in the frozen exe without depending on plugin collection.

The per-panel glyphs are **monochrome**: they are tinted at load time to a theme
color (via a ``SourceIn`` composite) so they read on the title bar and the Windows
menu in every theme. Callers pass no color to get the current theme's
window-text tint (:func:`panel_icon`); the title-bar style re-tints per active
state through :func:`tint_pixmap`. The application icon (:func:`app_icon`) is the
full-color brand mark and is never tinted.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from payette.paths import bundled_assets_dir
from payette.ui.theme import current_theme

# PANEL_ID → SVG filename stem. The three glance panels shipped first; the
# view/report panels reuse the glyph art already vendored under
# ``assets/icons`` (remittances / year-end / reports / roe), and the eleven report
# panels all share the ``reports`` glyph. Any id without a row here falls back to
# the neutral ``panel`` glyph (:data:`_FALLBACK_NAME`) — used for Import Batches.
_PANEL_ICON_NAMES: dict[str, str] = {
    # Home glance panels.
    "dashboard": "dashboard",
    "roster": "roster",
    "payruns": "payruns",
    # Converted view panels.
    "remittances": "remittances",
    "rq_remittances": "remittances",
    "yearend_t4": "year-end",
    "t4a": "year-end",
    "roe": "roe",
    # Converted report panels — one shared ledger glyph.
    "report_roster": "reports",
    "report_employee_detail": "reports",
    "report_register": "reports",
    "report_payroll_summary": "reports",
    "report_payment_register": "reports",
    "report_journal": "reports",
    "report_general_ledger": "reports",
    "report_trial_balance": "reports",
    "report_cost_of_labour": "reports",
    "report_remittance_recap": "reports",
    "report_t4_reconciliation": "reports",
}

# The glyph used for any panel id without a dedicated mapping above.
_FALLBACK_NAME = "panel"

# Sizes baked into each panel QIcon — covers the title-bar corner, the maximized
# menu-bar corner, and the Windows-menu entries across DPI scales.
_PANEL_ICON_SIZES: tuple[int, ...] = (16, 20, 24, 32, 48)

# Sizes baked into the application QIcon (taskbar / alt-tab / window corner).
_APP_ICON_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)

# Rendered-icon cache keyed by (svg stem, tint color name or ""). QIcon holds
# rasterised pixmaps, so caching avoids re-rendering on every open/refresh.
_ICON_CACHE: dict[tuple[str, str], QIcon] = {}


def _icons_dir() -> Path:
    """Return the bundled ``assets/icons`` directory (``_MEIPASS``-aware)."""
    return bundled_assets_dir() / "icons"


def icon_source_path(panel_id: str) -> Path:
    """Return the SVG path a panel id resolves to (unmapped → the fallback glyph)."""
    name = _PANEL_ICON_NAMES.get(panel_id, _FALLBACK_NAME)
    return _icons_dir() / f"{name}.svg"


def _render_pixmap(svg_path: Path, size: int, color: QColor | None) -> QPixmap:
    """Rasterise ``svg_path`` at ``size`` px, optionally tinted to a solid ``color``.

    Args:
        svg_path: The vendored SVG to render.
        size: The square pixel size to render at.
        color: When given, recolor the rendered silhouette to this solid color
            (alpha preserved) via a ``SourceIn`` composite; ``None`` keeps the
            SVG's own colors (used for the full-color app mark).

    Returns:
        The rendered (and optionally tinted) pixmap.
    """
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    QSvgRenderer(str(svg_path)).render(painter, QRectF(0, 0, size, size))
    painter.end()
    if color is not None:
        tint = QPainter(image)
        tint.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        tint.fillRect(image.rect(), color)
        tint.end()
    return QPixmap.fromImage(image)


def _build_icon(name: str, color: QColor | None, sizes: tuple[int, ...]) -> QIcon:
    """Build a multi-size :class:`QIcon` for ``assets/icons/<name>.svg``.

    A missing file yields a null ``QIcon`` (callers degrade gracefully rather than
    raising into the UI). Results are cached by ``(name, color)``.
    """
    key = (name, color.name() if color is not None else "")
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    svg_path = _icons_dir() / f"{name}.svg"
    icon = QIcon()
    if svg_path.exists():
        for size in sizes:
            icon.addPixmap(_render_pixmap(svg_path, size, color))
    _ICON_CACHE[key] = icon
    return icon


def _resolve_tint(color: str | QColor | None) -> QColor:
    """Resolve a tint argument to a concrete color (default: theme window-text)."""
    if color is None:
        return QColor(current_theme().window_text)
    return color if isinstance(color, QColor) else QColor(color)


def panel_icon(panel_id: str, color: str | QColor | None = None) -> QIcon:
    """Return the tinted glyph for a workspace panel.

    Args:
        panel_id: The panel's :attr:`~payette.ui.panels.base.WorkspacePanel.PANEL_ID`.
            Ids without a dedicated glyph fall back to the neutral panel icon.
        color: The tint. Defaults to the current theme's window-text color so the
            glyph reads on the title bar and the Windows menu; pass an explicit
            color to match a specific surface.

    Returns:
        A multi-size tinted :class:`QIcon` (null only if the asset is missing).
    """
    name = _PANEL_ICON_NAMES.get(panel_id, _FALLBACK_NAME)
    return _build_icon(name, _resolve_tint(color), _PANEL_ICON_SIZES)


def app_icon() -> QIcon:
    """Return the full-color application/brand icon (the red ``$`` badge)."""
    return _build_icon("app", None, _APP_ICON_SIZES)


def tint_pixmap(pixmap: QPixmap, color: QColor) -> QPixmap:
    """Return ``pixmap`` recolored to a solid ``color`` (alpha preserved).

    Used by the title-bar style to re-tint a panel's icon to the active/inactive
    caption text color at paint time. A null pixmap is returned unchanged.
    """
    if pixmap.isNull():
        return pixmap
    tinted = QPixmap(pixmap)
    painter = QPainter(tinted)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(tinted.rect(), color)
    painter.end()
    return tinted
