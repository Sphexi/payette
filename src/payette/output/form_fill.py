# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Fill operator-supplied official fillable government forms.

The **primary** tax-slip output: instead of drawing a facsimile, fill the
**real** CRA T4 / T4 Summary and Revenu Québec RL-1 **fillable PDF** with the
computed values, so the operator hands out (or files a copy of) the genuine
government form. The blank forms are **operator-supplied** (Crown copyright —
never bundled or committed; see :mod:`payette.output.form_templates`); when a
template is absent the caller falls back to the facsimile renderer.

This module is the **generic fill engine**; the per-form field maps (which data
value goes in which AcroForm field) live in :mod:`payette.output.layouts.t4_fill`
/ ``t4sum_fill`` / ``rl1_fill``. The engine is pure (no DB, no Qt, no logging of
PII): it takes a template path and a list of *instances* — each a
``{field_name: value}`` map for one filled copy of the template — fills a fresh
copy of the template per instance, and merges them into one PDF returned as bytes.

Wrinkles handled (validated against the 2025 CRA/RQ forms):

* **XFA / LiveCycle dynamic forms** (T4, T4 Summary) — the ``/XFA`` entry is
  dropped and ``/NeedAppearances`` set so ordinary viewers render the AcroForm
  layer's values (the RL-1 is a plain AcroForm and needs neither).
* **Read-only slots** — the T4's second slip on a page is XFA-gated read-only; the
  read-only flag is cleared on every field so both slips accept values.
* **Interactive artifacts** — pushbuttons ("Clear Data" / "Imprimer") and link
  annotations are removed so the output is a clean filled form.
* **Money format** — :func:`form_money` renders ``Decimal`` as ``"<dollars> <cents>"``
  (e.g. ``7200.00`` → ``"7200 00"``) so digits align to the forms' cents cell.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import cast

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

# Field-flag bits (PDF spec table 227): bit 1 = Read-only, bit 17 = Pushbutton.
_FF_READ_ONLY = 1 << 0
_FF_PUSHBUTTON = 1 << 16


def form_money(value: Decimal) -> str:
    """Format a money amount for a fillable box as ``"<dollars> <cents>"``.

    The CRA/RQ money boxes have a printed cents cell; a single space between the
    dollars and the two-digit cents makes the digits fall into the right cells
    (no thousands separators, no decimal point). E.g. ``7200.00`` → ``"7200 00"``,
    ``523.26`` → ``"523 26"``, ``0`` → ``"0 00"``. The input is a
    :class:`~decimal.Decimal`; never a float.

    Args:
        value: The amount to render.

    Returns:
        The space-separated dollars/cents string.
    """
    cents = int((value.quantize(Decimal("0.01")) * 100).to_integral_value())
    sign = "-" if cents < 0 else ""
    dollars, remainder = divmod(abs(cents), 100)
    return f"{sign}{dollars} {remainder:02d}"


def _clear_read_only(writer: PdfWriter) -> None:
    """Clear the read-only flag on every field so XFA-gated slots accept values."""
    for page in writer.pages:
        for annot in page.get("/Annots", []) or []:
            node: DictionaryObject | None = annot.get_object()
            while node is not None:
                if "/Ff" in node:
                    # NumberObject is an int subclass; typed as PdfObject here.
                    flags = cast(int, node["/Ff"])
                    node[NameObject("/Ff")] = NumberObject(flags & ~_FF_READ_ONLY)
                parent = node.get("/Parent")
                node = parent.get_object() if parent is not None else None


def _strip_interactive(writer: PdfWriter) -> None:
    """Remove pushbutton and link annotations (Clear Data / Imprimer / hyperlinks)."""
    for page in writer.pages:
        annots = page.get("/Annots")
        if not annots:
            continue
        kept: list[object] = []
        for ref in annots:
            obj = ref.get_object()
            is_pushbutton = (
                obj.get("/FT") == "/Btn" and int(obj.get("/Ff", 0) or 0) & _FF_PUSHBUTTON
            )
            is_link = obj.get("/Subtype") == "/Link"
            if is_pushbutton or is_link:
                continue
            kept.append(ref)
        page[NameObject("/Annots")] = ArrayObject(kept)


def _prepare(writer: PdfWriter, *, strip_xfa: bool) -> None:
    """Prepare a freshly-appended writer: drop XFA, request appearance regen, unlock."""
    acro = writer._root_object.get("/AcroForm")
    if acro is not None:
        acro = acro.get_object()
        if strip_xfa and "/XFA" in acro:
            del acro["/XFA"]
        acro[NameObject("/NeedAppearances")] = BooleanObject(True)
    _clear_read_only(writer)


def render_filled(
    template: Path | str,
    instances: Sequence[Mapping[str, str]],
    *,
    strip_xfa: bool,
) -> bytes:
    """Fill a fillable-PDF template once per instance and merge into one PDF.

    Each *instance* is a ``{fully_qualified_field_name: value}`` map describing one
    filled copy of the template — e.g. one T4 sheet carrying two employees' slips,
    or one RL-1 for one employee. A fresh copy of the template is filled per
    instance and all are concatenated, so field names never collide across
    instances (each copy keeps its own baked values).

    Args:
        template: Path to the operator-supplied blank fillable PDF.
        instances: The per-copy field maps, in output order. Must be non-empty.
        strip_xfa: Drop the ``/XFA`` entry (required for the LiveCycle T4 / T4
            Summary; harmless-but-unnecessary for the plain-AcroForm RL-1).

    Returns:
        The merged, filled PDF as bytes.

    Raises:
        ValueError: If ``instances`` is empty (nothing to fill).
    """
    if not instances:
        raise ValueError("No instances to fill")

    master = PdfWriter()
    template_path = str(template)
    for values in instances:
        writer = PdfWriter()
        writer.append(PdfReader(template_path))
        _prepare(writer, strip_xfa=strip_xfa)
        for page in writer.pages:
            # Unknown field names on a page are ignored; a value whose field lives
            # on another page is applied when that page is reached.
            writer.update_page_form_field_values(page, dict(values), auto_regenerate=False)
        _strip_interactive(writer)
        buffer = BytesIO()
        writer.write(buffer)
        buffer.seek(0)
        master.append(buffer)

    out = BytesIO()
    master.write(out)
    return out.getvalue()


def write_filled(
    template: Path | str,
    instances: Sequence[Mapping[str, str]],
    out_path: Path | str,
    *,
    strip_xfa: bool,
) -> Path:
    """Fill ``template`` for ``instances`` and write the merged PDF to ``out_path``.

    Thin wrapper over :func:`render_filled` that persists the bytes.

    Args:
        template: Path to the operator-supplied blank fillable PDF.
        instances: The per-copy field maps, in output order.
        out_path: Destination PDF path (parent directory must exist).
        strip_xfa: Whether to drop the ``/XFA`` entry (T4 / T4 Summary: yes).

    Returns:
        The written PDF path.
    """
    target = Path(out_path)
    target.write_bytes(render_filled(template, instances, strip_xfa=strip_xfa))
    return target
