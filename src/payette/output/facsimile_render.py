# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Coordinate-precise facsimile renderer for the government slips.

Draws a **faithful facsimile** of an official form as *our own* reportlab output:
the form's vector chrome (box rules, dashes, curves) and its labels (with exact
size / weight / rotation) are baked into a per-form **layout** under
``assets/facsimile/<form>.json`` (geometry lifted from the published form), and
the computed values are overlaid at the form's field rectangles. This is the
**fallback** the year-end renderers use when the operator has not supplied the
official fillable PDF for the fill path (:mod:`payette.output.form_fill`); the
value→field maps (:mod:`payette.output.layouts.t4_fill` / ``t4sum_fill`` /
``rl1_fill``) are shared between the two paths, so the facsimile and the filled
real form carry identical figures.

The renderer is pure (no DB, no Qt, no network) and depends only on reportlab and
the baked layout data (no PDF-parsing at runtime). No agency bitmap is
reproduced — the Government of Canada wordmark/flag is deliberately omitted (an
official federal symbol); the agency name renders as text.
"""

from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from payette.paths import bundled_assets_dir

# Default value ink colour (the dark blue the CRA/RQ fillable forms use for data).
_VALUE_RGB = (0.0, 0.0, 0.502)
_PAD = 2.0

# Typographic characters the base-14 Helvetica/WinAnsi cannot show → safe forms.
# The ambiguous-unicode keys are the whole point of this table (normalising them),
# so RUF001 is suppressed for this line.
_NORM = {"’": "'", "‘": "'", "“": '"', "”": '"', "—": "-", "ﬁ": "fi", "ﬂ": "fl"}  # noqa: RUF001
_WINANSI_OK = set(bytes(range(0x20, 0x7F)).decode("latin-1"))


def _norm_text(s: str) -> str:
    """Map characters reportlab's Helvetica cannot render to safe equivalents."""
    out: list[str] = []
    for ch in s:
        ch = _NORM.get(ch, ch)
        if len(ch) > 1 or ch in _WINANSI_OK:
            out.append(ch)
            continue
        # Any Unicode space separator (en/em/thin/nbsp) -> a normal space.
        if unicodedata.category(ch) == "Zs":
            out.append(" ")
            continue
        try:
            ch.encode("cp1252")
            out.append(ch)
        except UnicodeEncodeError:
            out.append("?")
    return "".join(out)


def load_layout(form_key: str) -> dict[str, Any]:
    """Load a baked facsimile layout by form key (``"t4"`` / ``"t4_summary"`` / ``"rl1"``).

    Args:
        form_key: The layout file stem under ``assets/facsimile``.

    Returns:
        The parsed layout dict (``mediabox``, ``paths``, ``texts``, ``fields``).

    Raises:
        FileNotFoundError: If the layout asset is missing.
    """
    path = bundled_assets_dir() / "facsimile" / f"{form_key}.json"
    layout: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return layout


def _draw_paths(c: canvas.Canvas, paths: Sequence[Mapping[str, Any]]) -> None:
    """Replay the form's vector chrome (rules, boxes, curves, dashes)."""
    for p in paths:
        c.saveState()
        c.setLineWidth(max(float(p["w"]), 0.4))
        c.setStrokeColorRGB(*p["sc"])
        c.setFillColorRGB(*p["fc"])
        if p["dash"]:
            c.setDash(p["dash"][0], p["dash"][1])
        path = c.beginPath()
        started = False
        for op in p["ops"]:
            kind = op[0]
            if kind == "m":
                path.moveTo(op[1], op[2])
                started = True
            elif kind == "l" and started:
                path.lineTo(op[1], op[2])
            elif kind == "c" and started:
                path.curveTo(op[1], op[2], op[3], op[4], op[5], op[6])
            elif kind == "h":
                path.close()
        stroke = 1 if p["paint"] in ("stroke", "both") else 0
        fill = 1 if p["paint"] in ("fill", "both") else 0
        c.drawPath(path, stroke=stroke, fill=fill, fillMode=1 if p.get("eo") else 0)
        c.restoreState()


def _draw_filled_triangle(c: canvas.Canvas, bb: Sequence[float]) -> None:
    """Draw the employee-name ► pointer (extracted as a rotated glyph) as a shape."""
    left, bottom, right, top = bb
    c.saveState()
    c.setFillColorRGB(0, 0, 0)
    tri = c.beginPath()
    tri.moveTo(left, bottom)
    tri.lineTo(left, top)
    tri.lineTo(right, (bottom + top) / 2.0)
    tri.close()
    c.drawPath(tri, stroke=0, fill=1)
    c.restoreState()


def _draw_texts(c: canvas.Canvas, texts: Sequence[Sequence[Any]]) -> None:
    """Draw the form's labels at their exact positions, size, weight, and rotation."""
    c.setFillColorRGB(0, 0, 0)
    for run in texts:
        x, y, size, angle, bold, s = run[0], run[1], run[2], run[3], run[4], run[5]
        bb = run[6] if len(run) > 6 else None
        if s.strip() in ("◄", "►") and bb:
            _draw_filled_triangle(c, bb)
            continue
        s = _norm_text(s).rstrip()
        if not s.strip():
            continue
        font = "Helvetica-Bold" if bold else "Helvetica"
        # The embedded form font is a touch narrower than Helvetica; scale each run
        # horizontally to its extracted ink width so unspaced labels keep spacing.
        hscale = 100.0
        if bb and len(s) >= 3:
            ink_w = (bb[2] - x) if angle in (0.0, 360.0) else (bb[3] - y)
            nat_w = stringWidth(s, font, size)
            if nat_w > 0 and ink_w > 0:
                hscale = max(82.0, min(112.0, 100.0 * ink_w / nat_w))
        tobj = c.beginText()
        if angle in (0.0, 360.0):
            tobj.setTextOrigin(x, y)
        else:
            rad = math.radians(angle)
            tobj.setTextTransform(math.cos(rad), math.sin(rad), -math.sin(rad), math.cos(rad), x, y)
        tobj.setFont(font, size)
        tobj.setHorizScale(hscale)
        tobj.textOut(s)
        c.drawText(tobj)


def _draw_value(c: canvas.Canvas, meta: Mapping[str, Any], text: str) -> None:
    """Draw one computed value inside its field rect, styled from the field's DA."""
    x0, y0, x1, y1 = meta["rect"]
    size = float(meta["size"])
    c.setFillColorRGB(*(meta.get("color") or list(_VALUE_RGB)))

    if meta["ft"] == "Btn":  # checkbox → a drawn check mark
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        s = size * 0.40
        c.saveState()
        c.setStrokeColorRGB(*(meta.get("color") or list(_VALUE_RGB)))
        c.setLineWidth(size * 0.16)
        c.setLineCap(0)
        c.setLineJoin(0)
        tick = c.beginPath()
        tick.moveTo(cx - s, cy + s * 0.15)
        tick.lineTo(cx - s * 0.25, cy - s * 0.75)
        tick.lineTo(cx + s, cy + s * 0.9)
        c.drawPath(tick, stroke=1, fill=0)
        c.restoreState()
        return

    font = "Helvetica-Bold" if meta.get("bold", True) else "Helvetica"
    c.setFont(font, size)
    lines = text.split("\n")
    if meta.get("ml"):  # multiline fields anchor at the top
        leading = size * 1.15
        by = y1 - _PAD - size * 0.85
        for line in lines:
            c.drawString(x0 + _PAD, by, _norm_text(line))
            by -= leading
        return

    body = _norm_text(lines[0])
    by = (y0 + y1) / 2.0 - size * 0.255  # centre the ascent/descent band
    q = 0 if meta["ft"] == "Ch" else meta.get("q", 0)
    if q == 1:
        c.drawCentredString((x0 + x1) / 2.0, by, body)
    elif q == 2:
        c.drawRightString(x1 - _PAD, by, body)
    else:
        c.drawString(x0 + _PAD, by, body)


def _draw_combo_button(c: canvas.Canvas, meta: Mapping[str, Any]) -> None:
    """Imitate the dropdown-button chrome the fillable form shows on empty combos."""
    x0, y0, x1, y1 = meta["rect"]
    bw, bh = min(16.0, (x1 - x0) - 4), (y1 - y0) - 3.5
    if bw <= 0 or bh <= 0:
        return
    bx0 = (x0 + x1) / 2.0 - bw / 2.0
    by0 = (y0 + y1) / 2.0 - bh / 2.0
    c.saveState()
    c.setFillColorRGB(0.87, 0.87, 0.87)
    c.setStrokeColorRGB(0.55, 0.55, 0.55)
    c.setLineWidth(0.6)
    c.rect(bx0, by0, bw, bh, stroke=1, fill=1)
    tw, th = 6.5, 4.0
    cx, cy = bx0 + bw / 2.0, by0 + bh / 2.0
    tri = c.beginPath()
    tri.moveTo(cx - tw / 2, cy + th / 2)
    tri.lineTo(cx + tw / 2, cy + th / 2)
    tri.lineTo(cx, cy - th / 2)
    tri.close()
    c.setFillColorRGB(0.15, 0.15, 0.15)
    c.drawPath(tri, stroke=0, fill=1)
    c.restoreState()


def render_facsimile(
    layout: Mapping[str, Any],
    value_maps: Sequence[Mapping[str, str]],
    out_path: Path | str,
) -> Path:
    """Render a facsimile PDF: one page per value map (form chrome + overlaid values).

    Args:
        layout: A loaded facsimile layout (see :func:`load_layout`).
        value_maps: One ``{field_name: value}`` map per output page — the same maps
            the fill path uses (e.g. ``t4_instance(slip)`` per employee).
        out_path: Destination PDF path (parent directory must exist).

    Returns:
        The written PDF path.

    Raises:
        ValueError: If ``value_maps`` is empty (nothing to render).
    """
    if not value_maps:
        raise ValueError("No value maps to render")

    mb = layout["mediabox"]
    width, height = mb[2] - mb[0], mb[3] - mb[1]
    target = Path(out_path)
    c = canvas.Canvas(str(target), pagesize=(width, height))
    fields: Mapping[str, Any] = layout["fields"]
    for values in value_maps:
        _draw_paths(c, layout["paths"])
        _draw_texts(c, layout["texts"])
        for name, meta in fields.items():
            value = values.get(name)
            if value:
                _draw_value(c, meta, value)
            elif meta["ft"] == "Ch":
                _draw_combo_button(c, meta)
        c.showPage()
    c.save()
    return target
