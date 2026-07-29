"""Tests for the switchable color themes.

Covers the data-defined theme registry, the palette/stylesheet application layer,
``System`` resolution, QSettings persistence, live-apply + Cancel-restore in the
settings dialog, the guarantee that a theme applies **while the vault is locked**
(so the unlock screen is themed), and the guarantee that the output/report code
paths never read the screen theme (so PDF/report output is theme-independent).

Runs headless (``QT_QPA_PLATFORM=offscreen`` via ``conftest``); QSettings is
redirected to a throwaway INI and cleared per test by the shared fixtures.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel
from pytestqt.qtbot import QtBot

import payette.output as output_pkg
from payette.db import gate
from payette.ui import theme
from payette.ui.dialogs import SettingsDialog
from payette.ui.theme import (
    DEFAULT_THEME,
    SELECTABLE_THEMES,
    SYSTEM_THEME,
    THEMES,
    apply_saved_theme,
    apply_theme,
    build_palette,
    build_stylesheet,
    current_theme,
    load_theme_name,
    mark_error_label,
    mark_hint_label,
    resolve_theme_name,
    save_theme_name,
)

_EXPECTED_NAMES = {
    "Light",
    "Dark",
    "High Contrast",
    "All Canada",
    "Boreal",
    "Prairie",
    "Maritime",
    "Aurora",
    "Sepia",
    "Slate",
}


class TestThemeRegistry:
    """The data-defined theme table."""

    def test_ships_ten_themes(self) -> None:
        assert len(THEMES) == 10
        assert set(THEMES) == _EXPECTED_NAMES

    def test_selectable_lists_system_first(self) -> None:
        assert SELECTABLE_THEMES[0] == SYSTEM_THEME
        assert set(SELECTABLE_THEMES[1:]) == _EXPECTED_NAMES

    def test_default_follows_system(self) -> None:
        assert DEFAULT_THEME == SYSTEM_THEME

    def test_all_tokens_are_valid_colors(self) -> None:
        # Every token on every theme must parse as a real color, or a palette
        # built from it would silently render black.
        token_fields = (
            "window",
            "window_text",
            "base",
            "alternate_base",
            "text",
            "button",
            "button_text",
            "accent",
            "accent_text",
            "disabled_text",
            "error",
            "hint",
            "group_row_bg",
        )
        for name, th in THEMES.items():
            for field in token_fields:
                value = getattr(th, field)
                assert QColor(value).isValid(), f"{name}.{field} = {value!r} is not a valid color"


class TestResolve:
    """Resolving a stored name to a concrete theme."""

    def test_system_resolves_to_light_or_dark(self) -> None:
        assert resolve_theme_name(SYSTEM_THEME) in {"Light", "Dark"}

    def test_concrete_name_passes_through(self) -> None:
        assert resolve_theme_name("Boreal") == "Boreal"

    def test_unknown_falls_back_to_a_real_theme(self) -> None:
        assert resolve_theme_name("Nonexistent") in THEMES

    def test_none_falls_back_to_a_real_theme(self) -> None:
        assert resolve_theme_name(None) in THEMES


class TestApplyTheme:
    """Applying a theme to the QApplication."""

    def test_uses_fusion_base_style(self, qapp: QApplication) -> None:
        apply_theme(qapp, "Dark")
        # The app style is the PayetteProxyStyle (crisp MDI title bars)
        # wrapping Fusion. The base QStyle must stay Fusion so QPalette is honored
        # on Windows (the native style ignores several roles the dark themes need).
        from payette.ui.style import PayetteProxyStyle
        from payette.ui.theme import installed_style

        style = installed_style()
        assert isinstance(style, PayetteProxyStyle)
        base = style.baseStyle()
        assert base is not None
        assert "fusion" in base.metaObject().className().lower()

    def test_sets_palette_window_color(self, qapp: QApplication) -> None:
        applied = apply_theme(qapp, "Dark")
        from PySide6.QtGui import QPalette

        assert applied.name == "Dark"
        assert qapp.palette().color(QPalette.ColorRole.Window) == QColor(THEMES["Dark"].window)

    def test_stylesheet_carries_error_and_hint_tokens(self, qapp: QApplication) -> None:
        apply_theme(qapp, "Sepia")
        sheet = qapp.styleSheet()
        assert THEMES["Sepia"].error in sheet
        assert THEMES["Sepia"].hint in sheet

    def test_current_theme_tracks_last_applied(self, qapp: QApplication) -> None:
        apply_theme(qapp, "Maritime")
        assert current_theme().name == "Maritime"
        apply_theme(qapp, "Slate")
        assert current_theme().name == "Slate"

    def test_apply_system_resolves_concrete(self, qapp: QApplication) -> None:
        applied = apply_theme(qapp, SYSTEM_THEME)
        assert applied.name in {"Light", "Dark"}

    def test_palette_dims_disabled_text(self) -> None:
        from PySide6.QtGui import QPalette

        palette = build_palette(THEMES["Light"])
        disabled = palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text)
        assert disabled == QColor(THEMES["Light"].disabled_text)

    def test_stylesheet_targets_theme_role_property(self) -> None:
        sheet = build_stylesheet(THEMES["Light"])
        assert 'themeRole="error"' in sheet
        assert 'themeRole="hint"' in sheet


class TestLabelHelpers:
    """The themeRole tagging helpers used to route the label color tokens."""

    def test_mark_error_label_sets_property(self, qapp: QApplication) -> None:
        label = mark_error_label(QLabel("bad"))
        assert label.property("themeRole") == "error"

    def test_mark_hint_label_sets_property(self, qapp: QApplication) -> None:
        label = mark_hint_label(QLabel("note"))
        assert label.property("themeRole") == "hint"


class TestPersistence:
    """QSettings round-trip (the non-vault store, readable while locked)."""

    def test_default_when_unset_is_system(self) -> None:
        assert load_theme_name() == SYSTEM_THEME

    def test_round_trip(self) -> None:
        save_theme_name("Boreal")
        assert load_theme_name() == "Boreal"

    def test_system_round_trips(self) -> None:
        save_theme_name(SYSTEM_THEME)
        assert load_theme_name() == SYSTEM_THEME

    def test_invalid_name_is_coerced_on_save(self) -> None:
        save_theme_name("Bogus")
        assert load_theme_name() == DEFAULT_THEME

    def test_stored_under_appearance_key(self) -> None:
        save_theme_name("Slate")
        assert QSettings("Payette", "Payette").value(theme.THEME_SETTING) == "Slate"


class TestAppliesWhileLocked:
    """The theme must apply before any vault is unlocked (unlock screen themed)."""

    def test_apply_saved_theme_needs_no_open_vault(self, qapp: QApplication) -> None:
        # Enable vault gating with no database open: any attempt to reach the
        # (vault-gated) app_settings would raise DatabaseLockedError. Reading and
        # applying the theme must still succeed — proving it does not touch the DB.
        gate.enable()
        try:
            save_theme_name("Aurora")
            applied = apply_saved_theme(qapp)
        finally:
            gate.disable()
        assert applied.name == "Aurora"
        assert current_theme().name == "Aurora"


class TestSettingsDialogTheme:
    """The Theme / Appearance control on the settings dialog."""

    def test_save_persists_selected_theme(self, qtbot: QtBot, initialized_db: Path) -> None:
        apply_theme(QApplication.instance(), "Light")  # type: ignore[arg-type]
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("Dark"))

        dialog._buttons.button(QDialogButtonBox.StandardButton.Save).click()

        assert dialog.result() == QDialog.DialogCode.Accepted
        assert load_theme_name() == "Dark"
        assert current_theme().name == "Dark"

    def test_live_preview_applies_on_change(self, qtbot: QtBot, initialized_db: Path) -> None:
        apply_theme(QApplication.instance(), "Light")  # type: ignore[arg-type]
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("Boreal"))
        # No Save yet — the change alone applies live.
        assert current_theme().name == "Boreal"

    def test_cancel_restores_prior_theme(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_theme_name("Maritime")
        apply_saved_theme(QApplication.instance())  # type: ignore[arg-type]
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.theme_combo.setCurrentIndex(dialog.theme_combo.findData("Dark"))
        assert current_theme().name == "Dark"  # previewed

        dialog.reject()

        assert current_theme().name == "Maritime"  # restored
        assert load_theme_name() == "Maritime"  # not persisted

    def test_loads_persisted_selection(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_theme_name("Prairie")
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog.theme_combo.currentData() == "Prairie"


class TestOutputThemeIndependence:
    """Output/report code must never read the screen theme."""

    def test_output_modules_import_no_qt(self) -> None:
        # Static guarantee that paystub/T4/ROE/cheque/report generation is
        # theme-independent: the output layer must not touch Qt at all — no
        # QApplication, no QPalette, no stylesheet — so its colors are fixed
        # reportlab/openpyxl constants regardless of the screen theme.
        output_dir = Path(output_pkg.__file__).parent
        offenders: list[str] = []
        for path in output_dir.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for token in ("PySide6", "payette.ui.theme"):
                if token in text:
                    offenders.append(f"{path.name}: {token}")
        assert not offenders, f"output must not read the screen theme: {offenders}"
