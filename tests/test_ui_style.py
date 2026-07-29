"""pytest tests for the MDI title-bar proxy style.

Headless (``QT_QPA_PLATFORM=offscreen``). The active-vs-inactive *text* color and
the proxy install are asserted directly; the active-window *background* indicator
is asserted end-to-end by grabbing two sub-windows and confirming the focused
caption paints a distinct color. Title-*text* glyph rendering is a headed-only
visual check (offscreen ships no fonts) and is not asserted here.
"""

from __future__ import annotations

import pytest
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QMdiArea, QTextEdit

from payette.ui.icons import panel_icon
from payette.ui.style import PayetteProxyStyle, title_text_color
from payette.ui.theme import THEMES, apply_theme, installed_style

_THEME_NAMES = list(THEMES)


def test_apply_theme_installs_proxy_style(qapp: QApplication) -> None:
    apply_theme(qapp, "Light")
    # QApplication.style() re-wraps the pointer as a generic style, so assert on
    # the Python object the theme module holds (which carries the paint override).
    style = installed_style()
    assert isinstance(style, PayetteProxyStyle)
    assert style.baseStyle() is not None  # Fusion base preserved


@pytest.mark.parametrize("name", _THEME_NAMES)
def test_title_text_color_distinguishes_active(name: str, qapp: QApplication) -> None:
    theme = THEMES[name]
    active = title_text_color(True, name)
    inactive = title_text_color(False, name)
    assert active == QColor(theme.accent_text)
    assert inactive == QColor(theme.window_text)
    # The active/inactive distinction holds in every curated theme.
    assert active != inactive


def _two_subwindows(area: QMdiArea) -> tuple[object, object]:
    first = area.addSubWindow(QTextEdit())
    first.setWindowTitle("Panel One")
    first.setWindowIcon(panel_icon("dashboard"))
    first.setGeometry(10, 10, 200, 120)
    second = area.addSubWindow(QTextEdit())
    second.setWindowTitle("Panel Two")
    second.setWindowIcon(panel_icon("roster"))
    second.setGeometry(230, 10, 200, 120)
    first.show()
    second.show()
    return first, second


def test_active_caption_is_distinct_from_inactive(qapp: QApplication) -> None:
    apply_theme(qapp, "Dark")
    area = QMdiArea()
    area.resize(480, 220)
    first, second = _two_subwindows(area)
    area.show()
    qapp.processEvents()
    area.setActiveSubWindow(second)  # second active → first inactive
    qapp.processEvents()

    # Sample the caption strip (above the client area, left of the buttons).
    inactive = first.grab().toImage().pixelColor(40, 6)
    active = second.grab().toImage().pixelColor(40, 6)
    assert active != inactive  # the focused window is obviously distinct


@pytest.mark.parametrize("name", _THEME_NAMES)
def test_titlebar_paints_without_error(name: str, qapp: QApplication) -> None:
    apply_theme(qapp, name)
    area = QMdiArea()
    area.resize(360, 200)
    sub = area.addSubWindow(QTextEdit())
    sub.setWindowTitle("A Panel With A Long Title That Must Elide")
    sub.setWindowIcon(panel_icon("payruns"))
    sub.setGeometry(10, 10, 200, 120)
    sub.show()
    area.show()
    qapp.processEvents()
    # Exercises PayetteProxyStyle._draw_title_bar (base draw + icon + text + elide).
    assert not sub.grab().toImage().isNull()
