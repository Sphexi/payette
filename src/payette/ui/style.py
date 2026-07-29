# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Custom title-bar treatment for the MDI workspace.

The Fusion style renders the **active** :class:`~PySide6.QtWidgets.QMdiSubWindow`
caption with an embossed bold font that separates into a doubled/blurry title on
fractional-DPI displays (a long-standing Qt issue). An earlier quick fix that
styled ``QMdiSubWindow::title`` was reverted — it produced a flat colored bar and
lost the active-vs-inactive distinction in several themes.

:class:`PayetteProxyStyle` is the proper fix. It wraps Fusion and overrides only
the title-bar complex control:

* Fusion still paints the caption **background**, the window **frame**, and every
  title-bar **button** — so the active window keeps its theme-accent caption (the
  active-window indicator, driven by the theme palette) and min/maximize/
  close keep working (hit-testing is inherited unchanged; only drawing is
  overridden).
* The title **text** is repainted in a single, crisp, non-embossed pass — this is
  what removes the doubling.
* The per-panel **icon** is re-tinted to the caption's text color so the glyph
  reads on both the active (accent) and inactive (window) caption in every theme.

The redraw colors are the theme tokens whose palette roles Fusion uses
for the caption itself (verified empirically): the active caption is the accent
color → text/icon in ``accent_text``; the inactive caption is the window color →
text/icon in ``window_text``. Colors are read at paint time from
:func:`~payette.ui.theme.current_theme`, so a live theme switch repaints correctly
with no re-instantiation.
"""

from __future__ import annotations

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter
from PySide6.QtWidgets import (
    QProxyStyle,
    QStyle,
    QStyleFactory,
    QStyleOptionComplex,
    QStyleOptionTitleBar,
    QWidget,
)

# The base style the proxy delegates to. Fusion honors QPalette on every platform
# (the native Windows style ignores several roles the dark themes depend on), so
# the whole theme system is built on it — the proxy must keep that base.
_BASE_STYLE_NAME = "Fusion"

# Left buffer (px) between the caption icon and the (left-aligned) title text so
# the two never touch. Fusion's label sub-rect can start flush against the icon.
_TITLE_TEXT_LEFT_PAD = 8


class PayetteProxyStyle(QProxyStyle):
    """A Fusion-based proxy that paints crisp, theme-aware MDI title bars."""

    def __init__(self) -> None:
        """Wrap a fresh Fusion base style."""
        super().__init__(QStyleFactory.create(_BASE_STYLE_NAME))

    def drawComplexControl(  # noqa: N802 - Qt override name
        self,
        control: QStyle.ComplexControl,
        option: QStyleOptionComplex,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        """Draw the MDI title bar ourselves; delegate every other control to Fusion."""
        if control == QStyle.ComplexControl.CC_TitleBar and isinstance(
            option, QStyleOptionTitleBar
        ):
            self._draw_title_bar(option, painter, widget)
            return
        super().drawComplexControl(control, option, painter, widget)

    def _draw_title_bar(
        self,
        option: QStyleOptionTitleBar,
        painter: QPainter,
        widget: QWidget | None,
    ) -> None:
        """Repaint a sub-window caption: Fusion chrome + crisp text + tinted icon."""
        # Local imports break the theme <-> style import cycle (theme.apply_theme
        # installs this style; this style reads the live theme).
        from payette.ui.icons import tint_pixmap
        from payette.ui.theme import current_theme

        theme = current_theme()
        active = bool(option.state & QStyle.StateFlag.State_Active) or bool(
            option.titleBarState & Qt.WindowState.WindowActive.value
        )
        fg = QColor(theme.accent_text if active else theme.window_text)

        # 1. Let Fusion draw the caption background, frame, and buttons — with the
        #    icon and text suppressed so we can repaint them crisply on top. Call
        #    the base style *directly* (not super()): a QProxyStyle re-dispatches
        #    drawComplexControl back through this override, which would recurse.
        base = QStyleOptionTitleBar(option)
        base.text = ""
        base.icon = QIcon()
        base_style = self.baseStyle()
        if base_style is not None:
            base_style.drawComplexControl(QStyle.ComplexControl.CC_TitleBar, base, painter, widget)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        # 2. Re-tinted per-panel icon in the system-menu slot.
        icon_rect = self._title_sub_rect(option, QStyle.SubControl.SC_TitleBarSysMenu, widget)
        has_icon = not option.icon.isNull() and icon_rect.isValid() and not icon_rect.isEmpty()
        if has_icon:
            extent = max(1, min(icon_rect.width(), icon_rect.height()) - 2)
            pixmap = tint_pixmap(option.icon.pixmap(QSize(extent, extent)), fg)
            target = QRect(0, 0, pixmap.width(), pixmap.height())
            target.moveCenter(icon_rect.center())
            painter.drawPixmap(target, pixmap)

        # 3. Crisp, single-pass title text (kills Fusion's embossed doubling), left-
        #    aligned but inset so it always clears the caption icon.
        label_rect = self._title_sub_rect(option, QStyle.SubControl.SC_TitleBarLabel, widget)
        if option.text and label_rect.isValid() and not label_rect.isEmpty():
            text_rect = QRect(label_rect)
            left = label_rect.left() + _TITLE_TEXT_LEFT_PAD
            if has_icon:
                left = max(left, icon_rect.right() + _TITLE_TEXT_LEFT_PAD)
            text_rect.setLeft(min(left, label_rect.right()))
            painter.setPen(fg)
            elided = painter.fontMetrics().elidedText(
                option.text, Qt.TextElideMode.ElideRight, text_rect.width()
            )
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                elided,
            )
        painter.restore()

    def _title_sub_rect(
        self,
        option: QStyleOptionTitleBar,
        subcontrol: QStyle.SubControl,
        widget: QWidget | None,
    ) -> QRect:
        """Return a title-bar sub-control rect (Qt accepts a ``None`` widget here)."""
        return self.subControlRect(
            QStyle.ComplexControl.CC_TitleBar,
            option,
            subcontrol,
            widget,  # type: ignore[arg-type]  # PySide6 stub over-narrows to QWidget
        )


def title_text_color(active: bool, theme_name: str | None = None) -> QColor:
    """Return the caption text/icon color for the active/inactive state.

    Exposed as a pure helper so the active-vs-inactive distinction is assertable
    headless without pixel-diffing. Uses the current theme when ``theme_name`` is
    omitted.
    """
    from payette.ui.theme import current_theme, get_theme

    theme = get_theme(theme_name) if theme_name is not None else current_theme()
    return QColor(theme.accent_text if active else theme.window_text)
