# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Switchable color themes for the Payette desktop app.

Themes are defined **as data** — a table of ``name -> Theme`` records, each a set
of color tokens — so shipping a new theme is a data change here, not new widget
code. A theme is applied by building a :class:`~PySide6.QtGui.QPalette` from its
tokens and installing it on the process :class:`~PySide6.QtWidgets.QApplication`
over the **Fusion** style (the native Windows style ignores several palette roles,
which would break the dark themes). Three app-specific tokens that a plain palette
cannot carry — the validation-error color, the muted hint color, and the report
group-row shading — are exposed separately: ``error``/``hint`` through a tiny
global stylesheet keyed on the ``themeRole`` dynamic property (so they live-update
on a theme switch), and ``group_row_bg`` read from :func:`current_theme` when a
report model is populated.

Persistence lives in **``QSettings``**, not the ``app_settings`` table: the chosen
theme must apply *before* the vault is unlocked (the lock/unlock screen is themed
too), and ``app_settings`` lives inside the encrypted vault, unreadable while
locked. This mirrors how the idle-lock preference is stored.

Screen-only: nothing in :mod:`payette.output` reads the application palette, so
paystub/T4/report output is identical under every theme.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QLabel

# QSettings key for the chosen theme. Kept in the fixed Payette scope alongside
# ``security/idle_lock_minutes`` and ``database/last_vault_path`` so it is
# readable while the vault is locked.
THEME_SETTING = "appearance/theme"

# The literal sentinel meaning "follow the Windows light/dark setting". Resolved
# to ``"Light"`` or ``"Dark"`` at apply time, never stored as a concrete theme.
SYSTEM_THEME = "System"

# Dynamic property name used to route the two label color tokens through the
# global stylesheet (``QLabel[themeRole="error"]`` / ``[themeRole="hint"]``).
THEME_ROLE_PROPERTY = "themeRole"
THEME_ROLE_ERROR = "error"
THEME_ROLE_HINT = "hint"


@dataclass(frozen=True)
class Theme:
    """A named palette: the color tokens one theme supplies.

    All values are ``#rrggbb`` strings. Most map onto :class:`QPalette` roles;
    :attr:`error`, :attr:`hint`, and :attr:`group_row_bg` are the three
    app-specific tokens a plain palette cannot carry.
    """

    name: str
    dark: bool
    window: str
    window_text: str
    base: str
    alternate_base: str
    text: str
    button: str
    button_text: str
    accent: str
    accent_text: str
    disabled_text: str
    error: str
    hint: str
    group_row_bg: str


# --------------------------------------------------------------------------- #
# WCAG contrast helpers. Pure ``#rrggbb`` arithmetic — used by the
# theme-contrast guard test to keep every curated theme's functional tokens
# (error / hint / accent) legible on the surfaces the dashboard renders them on
# (the base and the report/dashboard ``group_row_bg``).
# --------------------------------------------------------------------------- #
def _channel_luminance(value: int) -> float:
    """Linearize one 0-255 sRGB channel for the WCAG relative-luminance formula."""
    c = value / 255
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(hex_color: str) -> float:
    """Return the WCAG relative luminance (0-1) of a ``#rrggbb`` color."""
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    return (
        0.2126 * _channel_luminance(r)
        + 0.7152 * _channel_luminance(g)
        + 0.0722 * _channel_luminance(b)
    )


def contrast_ratio(foreground: str, background: str) -> float:
    """Return the WCAG contrast ratio (1.0-21.0) between two ``#rrggbb`` colors."""
    lf, lb = relative_luminance(foreground), relative_luminance(background)
    hi, lo = max(lf, lb), min(lf, lb)
    return (hi + 0.05) / (lo + 0.05)


# --------------------------------------------------------------------------- #
# Theme registry (data-defined). Add a row to ship a new theme.
# --------------------------------------------------------------------------- #
_THEME_LIST: tuple[Theme, ...] = (
    Theme(
        name="Light",
        dark=False,
        window="#f0f0f0",
        window_text="#202020",
        base="#ffffff",
        alternate_base="#f5f5f5",
        text="#202020",
        button="#e6e6e6",
        button_text="#202020",
        accent="#2b6cb0",
        accent_text="#ffffff",
        disabled_text="#9e9e9e",
        error="#b00020",
        hint="#6b6b6b",
        group_row_bg="#e8eef5",
    ),
    Theme(
        name="Dark",
        dark=True,
        window="#2b2b2b",
        window_text="#e6e6e6",
        base="#1e1e1e",
        alternate_base="#262626",
        text="#e6e6e6",
        button="#3a3a3a",
        button_text="#e6e6e6",
        accent="#4a90d9",
        accent_text="#ffffff",
        disabled_text="#6f6f6f",
        error="#ff6b6b",
        hint="#9a9a9a",
        group_row_bg="#33404d",
    ),
    Theme(
        name="High Contrast",
        dark=True,
        window="#000000",
        window_text="#ffffff",
        base="#000000",
        alternate_base="#141414",
        text="#ffffff",
        button="#000000",
        button_text="#ffff00",
        accent="#ffff00",
        accent_text="#000000",
        disabled_text="#8a8a8a",
        error="#ff5555",
        hint="#d0d0d0",
        group_row_bg="#1a1a1a",
    ),
    Theme(
        name="All Canada",
        dark=False,
        window="#ffffff",
        window_text="#1a1a1a",
        base="#ffffff",
        alternate_base="#fff2f2",
        text="#1a1a1a",
        button="#f4f4f4",
        button_text="#a5001a",
        accent="#d80621",
        accent_text="#ffffff",
        disabled_text="#b09aa0",
        error="#a5001a",
        hint="#8a5a5a",
        group_row_bg="#ffe0e0",
    ),
    Theme(
        name="Boreal",
        dark=True,
        window="#16211b",
        window_text="#dfeee4",
        base="#101a15",
        alternate_base="#17241d",
        text="#dfeee4",
        button="#23342a",
        button_text="#dfeee4",
        accent="#3fa06a",
        accent_text="#05130b",
        disabled_text="#6a7d72",
        error="#ff7b6b",
        hint="#8fa89a",
        group_row_bg="#1d3227",
    ),
    Theme(
        name="Prairie",
        dark=False,
        window="#f5ecd6",
        window_text="#3a2f1b",
        base="#fffaf0",
        alternate_base="#f2e7cf",
        text="#3a2f1b",
        button="#e6d5ab",
        button_text="#3a2f1b",
        # Deepened from #c8912a so the gold accent clears the WCAG 3:1 guard on the
        # near-white base and the group-row shading: 2.68/2.13 → 4.55/3.62.
        accent="#9a6a0c",
        accent_text="#ffffff",
        disabled_text="#a89b7c",
        error="#9c1420",
        hint="#7d6a44",
        group_row_bg="#efe0bf",
    ),
    Theme(
        name="Maritime",
        dark=False,
        window="#e7f0f3",
        window_text="#10303a",
        base="#ffffff",
        alternate_base="#dcebef",
        text="#10303a",
        button="#cfe2e8",
        button_text="#10303a",
        accent="#0e7c9b",
        accent_text="#ffffff",
        disabled_text="#8aa5ad",
        error="#9c1420",
        hint="#4f7a86",
        group_row_bg="#d3e6ec",
    ),
    Theme(
        name="Aurora",
        dark=True,
        window="#1b1e2b",
        window_text="#e6e8f0",
        base="#14161f",
        alternate_base="#1c1f2c",
        text="#e6e8f0",
        button="#2a2e40",
        button_text="#e6e8f0",
        accent="#8a6cff",
        accent_text="#ffffff",
        disabled_text="#6b7086",
        error="#ff6b8a",
        hint="#9aa0bc",
        group_row_bg="#23283a",
    ),
    Theme(
        name="Sepia",
        dark=False,
        window="#f0e6d2",
        window_text="#43372a",
        base="#f8f1e3",
        alternate_base="#ece0ca",
        text="#43372a",
        button="#e2d4ba",
        button_text="#43372a",
        accent="#9c6b3f",
        accent_text="#ffffff",
        disabled_text="#a99a82",
        error="#a3301f",
        hint="#7a6a52",
        group_row_bg="#e8dabf",
    ),
    Theme(
        name="Slate",
        dark=False,
        window="#eceff2",
        window_text="#23303a",
        base="#ffffff",
        alternate_base="#e2e7ec",
        text="#23303a",
        button="#d7dee4",
        button_text="#23303a",
        accent="#4a6b8a",
        accent_text="#ffffff",
        disabled_text="#96a3ad",
        error="#b00020",
        hint="#5a6a76",
        group_row_bg="#e0e6ec",
    ),
)

# name -> Theme, in registry order.
THEMES: dict[str, Theme] = {theme.name: theme for theme in _THEME_LIST}

# The default theme name persisted for a fresh install: follow the OS setting.
DEFAULT_THEME = SYSTEM_THEME

# Selectable options in the settings combo, System first then the concrete set.
SELECTABLE_THEMES: tuple[str, ...] = (SYSTEM_THEME, *THEMES.keys())

# The concrete theme fallen back to when the OS scheme cannot be determined.
_FALLBACK_THEME = "Light"

# Last-applied concrete theme, exposed via ``current_theme`` for the tokens a
# palette cannot carry (report group-row shading). Defaults to Light until the
# first ``apply_theme`` call.
_current: Theme = THEMES[_FALLBACK_THEME]

# The proxy style installed by :func:`apply_theme`. Held here so the
# Python object — which carries the custom title-bar paint override — cannot be
# garbage-collected while the C++ QApplication owns it, and so tests can confirm it
# is installed (``QApplication.style()`` re-wraps the pointer as a generic style,
# losing the Python subclass identity).
_installed_style: object | None = None


def _system_theme_name() -> str:
    """Return ``"Dark"`` or ``"Light"`` from the OS color scheme.

    Uses :meth:`QStyleHints.colorScheme` when available (Qt 6.5+); falls back to
    ``"Light"`` when there is no application yet or the enum is unavailable.
    """
    if QGuiApplication.instance() is None:
        return _FALLBACK_THEME
    hints = QGuiApplication.styleHints()
    scheme = getattr(hints, "colorScheme", None)
    if scheme is None:  # pragma: no cover - older Qt without colorScheme()
        return _FALLBACK_THEME
    try:
        return "Dark" if scheme() == Qt.ColorScheme.Dark else "Light"
    except (AttributeError, TypeError):  # pragma: no cover - defensive
        return _FALLBACK_THEME


def resolve_theme_name(name: str | None) -> str:
    """Resolve a stored theme name to a concrete key in :data:`THEMES`.

    ``"System"`` resolves to ``"Light"``/``"Dark"`` per the OS setting; an
    unknown or ``None`` name falls back to the resolved default.

    Args:
        name: The stored theme name (may be ``"System"``, a concrete name, an
            unknown string, or ``None``).

    Returns:
        A concrete theme name guaranteed to be a key of :data:`THEMES`.
    """
    if name == SYSTEM_THEME:
        return _system_theme_name()
    if name in THEMES:
        return name
    # Unknown/None: honor the default (which itself may be System).
    if DEFAULT_THEME == SYSTEM_THEME:
        return _system_theme_name()
    return DEFAULT_THEME if DEFAULT_THEME in THEMES else _FALLBACK_THEME


def get_theme(name: str | None) -> Theme:
    """Return the concrete :class:`Theme` for a stored name (resolving System)."""
    return THEMES[resolve_theme_name(name)]


def build_palette(theme: Theme) -> QPalette:
    """Build a :class:`QPalette` from a theme's tokens.

    Args:
        theme: The theme to translate into palette color roles.

    Returns:
        A palette carrying the theme's window/base/text/button/accent colors and
        a dimmed ``Disabled`` group.
    """
    palette = QPalette()
    role = QPalette.ColorRole
    palette.setColor(role.Window, QColor(theme.window))
    palette.setColor(role.WindowText, QColor(theme.window_text))
    palette.setColor(role.Base, QColor(theme.base))
    palette.setColor(role.AlternateBase, QColor(theme.alternate_base))
    palette.setColor(role.Text, QColor(theme.text))
    palette.setColor(role.Button, QColor(theme.button))
    palette.setColor(role.ButtonText, QColor(theme.button_text))
    palette.setColor(role.BrightText, QColor(theme.error))
    palette.setColor(role.Highlight, QColor(theme.accent))
    palette.setColor(role.HighlightedText, QColor(theme.accent_text))
    palette.setColor(role.ToolTipBase, QColor(theme.base))
    palette.setColor(role.ToolTipText, QColor(theme.text))
    palette.setColor(role.PlaceholderText, QColor(theme.hint))
    palette.setColor(role.Link, QColor(theme.accent))

    disabled = QPalette.ColorGroup.Disabled
    palette.setColor(disabled, role.WindowText, QColor(theme.disabled_text))
    palette.setColor(disabled, role.Text, QColor(theme.disabled_text))
    palette.setColor(disabled, role.ButtonText, QColor(theme.disabled_text))
    return palette


def build_stylesheet(theme: Theme) -> str:
    """Return the narrow global stylesheet carrying the label color tokens.

    Only the ``error``/``hint`` label colors are routed here, keyed on the
    ``themeRole`` dynamic property, so re-installing the stylesheet on a theme
    switch re-colors those labels without touching any other widget.

    Args:
        theme: The theme whose ``error``/``hint`` colors to emit.

    Returns:
        A small CSS-like stylesheet string.
    """
    return (
        f'QLabel[{THEME_ROLE_PROPERTY}="{THEME_ROLE_ERROR}"] {{ color: {theme.error}; }}\n'
        f'QLabel[{THEME_ROLE_PROPERTY}="{THEME_ROLE_HINT}"] {{ color: {theme.hint}; }}\n'
    )


def apply_theme(app: QApplication, name: str | None) -> Theme:
    """Apply a theme to the application; return the concrete theme applied.

    Installs the Fusion style, the theme's palette, and the label-token
    stylesheet. Idempotent and safe to call at startup and on every live change.
    ``"System"`` is resolved to the current OS light/dark theme.

    Args:
        app: The process :class:`QApplication`.
        name: The stored theme name (may be ``"System"`` or a concrete name).

    Returns:
        The concrete :class:`Theme` that was applied.
    """
    global _current, _installed_style
    theme = get_theme(name)
    # Install the Payette proxy style — a Fusion-based QProxyStyle
    # that paints crisp, theme-aware MDI title bars. Fusion honors QPalette on
    # every platform; set the style before the palette because switching style
    # resets the palette to the style's standard one. Imported locally to break
    # the theme <-> style import cycle (the style reads the live theme at paint).
    # Keep a Python reference (`_installed_style`) so the override survives GC.
    from payette.ui.style import PayetteProxyStyle

    style = PayetteProxyStyle()
    _installed_style = style
    app.setStyle(style)
    app.setPalette(build_palette(theme))
    app.setStyleSheet(build_stylesheet(theme))
    _current = theme
    return theme


def current_theme() -> Theme:
    """Return the concrete theme most recently applied (Light before any apply)."""
    return _current


def installed_style() -> object | None:
    """Return the proxy style installed by :func:`apply_theme` (``None`` before it).

    Returns the actual Python style object (a
    :class:`~payette.ui.style.PayetteProxyStyle`), unlike
    :meth:`QApplication.style`, which re-wraps the C++ pointer as a generic style.
    """
    return _installed_style


def _settings() -> QSettings:
    """Return a QSettings bound to Payette's fixed organization/application scope."""
    return QSettings("Payette", "Payette")


def load_theme_name() -> str:
    """Return the persisted theme name, or the default when unset/invalid.

    The stored value may be ``"System"`` or any concrete theme name; anything
    else falls back to :data:`DEFAULT_THEME`.

    Returns:
        A theme name suitable for :func:`apply_theme` (``"System"`` or a key of
        :data:`THEMES`).
    """
    raw = _settings().value(THEME_SETTING, DEFAULT_THEME)
    name = str(raw) if raw is not None else DEFAULT_THEME
    if name == SYSTEM_THEME or name in THEMES:
        return name
    return DEFAULT_THEME


def save_theme_name(name: str) -> None:
    """Persist the chosen theme name to QSettings (``appearance/theme``).

    Args:
        name: ``"System"`` or a concrete theme name. Unknown values are coerced
            to :data:`DEFAULT_THEME` so the store never holds a bad value.
    """
    stored = name if (name == SYSTEM_THEME or name in THEMES) else DEFAULT_THEME
    settings = _settings()
    settings.setValue(THEME_SETTING, stored)
    settings.sync()


def apply_saved_theme(app: QApplication) -> Theme:
    """Apply the persisted theme (called once at startup). Returns the theme."""
    return apply_theme(app, load_theme_name())


def mark_error_label(label: QLabel) -> QLabel:
    """Tag a label as validation-error text so the theme colors it.

    Sets the ``themeRole`` dynamic property the global stylesheet keys on, so the
    label picks up the current theme's ``error`` color and live-updates on a
    theme switch. Returns the label for chaining.
    """
    label.setProperty(THEME_ROLE_PROPERTY, THEME_ROLE_ERROR)
    return label


def mark_hint_label(label: QLabel) -> QLabel:
    """Tag a label as muted hint/note text so the theme colors it.

    Sets the ``themeRole`` dynamic property the global stylesheet keys on, so the
    label picks up the current theme's ``hint`` color and live-updates on a theme
    switch. Returns the label for chaining.
    """
    label.setProperty(THEME_ROLE_PROPERTY, THEME_ROLE_HINT)
    return label
