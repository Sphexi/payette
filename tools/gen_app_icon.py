"""Generate the multi-resolution Windows ``app.ico`` from ``app.svg``.

Payette's runtime icons are authored as SVG (``src/payette/assets/icons/*.svg``)
so they stay crisp at any fractional-DPI scale. Windows, however, needs a
classic ``.ico`` for the **executable file icon** (the icon Explorer / the taskbar
show for ``payette.exe``), which ``payette.spec`` passes to ``EXE(icon=...)``.

This throwaway dev tool rasterises ``app.svg`` to the standard icon sizes and
packs them into a PNG-compressed ``.ico`` (Vista+ format). It is **not** shipped
in the exe and is **not** a runtime or CI dependency — it only needs PySide6
(already a dev/runtime dep), so no new dependency (e.g. Pillow) is introduced.

Run it once whenever ``app.svg`` changes, then commit the regenerated ``app.ico``:

    # from the repository root
    python tools/gen_app_icon.py

Output: ``src/payette/assets/icons/app.ico`` (overwritten in place).
"""

from __future__ import annotations

import os
import struct
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

# The standard Windows icon resolutions to embed. 256 is stored with a width/height
# byte of 0 per the ICO spec (0 means 256).
_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SVG = _REPO_ROOT / "src" / "payette" / "assets" / "icons" / "app.svg"
_ICO = _REPO_ROOT / "src" / "payette" / "assets" / "icons" / "app.ico"


def _render_png_bytes(svg: Path, size: int) -> bytes:
    """Rasterise ``svg`` to a ``size``-by-``size`` transparent PNG and return the bytes."""
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    QSvgRenderer(str(svg)).render(painter, QRectF(0, 0, size, size))
    painter.end()

    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(buffer.data())


def _pack_ico(pngs: list[tuple[int, bytes]]) -> bytes:
    """Pack ``(size, png_bytes)`` entries into a Vista+ PNG-compressed ICO file."""
    count = len(pngs)
    header = struct.pack("<HHH", 0, 1, count)  # reserved=0, type=1 (icon), count
    entries = bytearray()
    payload = bytearray()
    offset = 6 + 16 * count  # header + one 16-byte directory entry per image
    for size, data in pngs:
        dim = 0 if size >= 256 else size  # 0 encodes 256 in the ICO dir entry
        entries += struct.pack(
            "<BBBBHHII",
            dim,  # width
            dim,  # height
            0,  # color count (0 for truecolor)
            0,  # reserved
            1,  # color planes
            32,  # bits per pixel
            len(data),  # image byte size
            offset,  # image byte offset
        )
        payload += data
        offset += len(data)
    return bytes(header + entries + payload)


def main() -> None:
    """Render every size and write the packed ``app.ico`` beside ``app.svg``."""
    _app = QApplication([])  # QSvgRenderer/QPainter need a running QApplication
    if not _SVG.exists():
        raise SystemExit(f"missing source SVG: {_SVG}")
    pngs = [(size, _render_png_bytes(_SVG, size)) for size in _SIZES]
    _ICO.write_bytes(_pack_ico(pngs))
    print(f"wrote {_ICO} ({_ICO.stat().st_size} bytes, sizes={list(_SIZES)})")


if __name__ == "__main__":
    main()
