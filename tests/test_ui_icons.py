"""pytest tests for the workspace icon set.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
The offscreen platform ships no fonts, but SVG glyphs are vector paths — they
rasterise fine — so icon rendering is fully testable here (title-bar *text*
rendering is a headed-only visual check, per the session note).
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from PySide6.QtGui import QIcon, QImage

from payette.ui import icons
from payette.ui.panels import DEFAULT_PANELS

_PANEL_IDS = [cls.PANEL_ID for cls in DEFAULT_PANELS]


def _image(icon: QIcon, size: int = 24) -> QImage:
    """Rasterise an icon to a comparable image."""
    return icon.pixmap(size, size).toImage()


@pytest.mark.parametrize("panel_id", _PANEL_IDS)
def test_panel_has_source_svg(panel_id: str, qapp: object) -> None:
    path = icons.icon_source_path(panel_id)
    assert path.exists(), f"missing vendored glyph for {panel_id}: {path}"
    assert path.suffix == ".svg"


@pytest.mark.parametrize("panel_id", _PANEL_IDS)
def test_panel_icon_is_non_generic(panel_id: str, qapp: object) -> None:
    icon = icons.panel_icon(panel_id)
    assert not icon.isNull()
    assert not icon.pixmap(16, 16).isNull()


def test_panel_icons_are_visually_distinct(qapp: object) -> None:
    images = [_image(icons.panel_icon(pid)) for pid in _PANEL_IDS]
    for i in range(len(images)):
        for j in range(i + 1, len(images)):
            assert images[i] != images[j], f"panels {_PANEL_IDS[i]}/{_PANEL_IDS[j]} share a glyph"


def test_unknown_panel_falls_back_to_neutral_glyph(qapp: object) -> None:
    assert icons.icon_source_path("does-not-exist").name == "panel.svg"
    assert not icons.panel_icon("does-not-exist").isNull()


def test_app_icon_is_multisize(qapp: object) -> None:
    icon = icons.app_icon()
    assert not icon.isNull()
    assert len(icon.availableSizes()) >= 3
    assert not icon.pixmap(256, 256).isNull()


def test_tint_recolors_to_solid(qapp: object) -> None:
    dark = icons.panel_icon("dashboard", "#000000")
    light = icons.panel_icon("dashboard", "#ffffff")
    # Same silhouette, different tint → different rasters.
    assert _image(dark) != _image(light)
    # Every opaque pixel of the light-tinted glyph is (near) white.
    img = _image(light, 32)
    opaque = [
        img.pixelColor(x, y)
        for x in range(img.width())
        for y in range(img.height())
        if img.pixelColor(x, y).alpha() > 200
    ]
    assert opaque, "glyph rendered empty"
    assert all(c.red() > 200 and c.green() > 200 and c.blue() > 200 for c in opaque)


def test_icons_resolve_when_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qapp: object
) -> None:
    # Mirror the PyInstaller layout: assets under <_MEIPASS>/payette/assets.
    real_dir = icons._icons_dir()
    frozen_icons = tmp_path / "payette" / "assets" / "icons"
    frozen_icons.parent.mkdir(parents=True)
    shutil.copytree(real_dir, frozen_icons)

    icons._ICON_CACHE.clear()
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    try:
        assert icons._icons_dir() == frozen_icons.resolve()
        assert icons.icon_source_path("dashboard").exists()
        assert not icons.panel_icon("dashboard").isNull()
        assert not icons.app_icon().isNull()
    finally:
        icons._ICON_CACHE.clear()  # drop frozen-path icons so later tests rebuild
