"""Tests for the fillable-PDF fill engine (§26 form_fill).

The real CRA/RQ fillable blanks are Crown copyright, operator-supplied, and
gitignored — never available in CI. These tests never touch them. Instead each
test that needs a fillable AcroForm builds a small **synthetic** one at test
time with ``reportlab``'s ``acroForm.textfield``/``.checkbox`` helpers, fills it
through :mod:`payette.output.form_fill`, and reads the result back with
``pypdf`` — exercising the same fill/merge machinery the real T4/T4
Summary/RL-1 templates go through, without depending on their content.

:func:`resolve_template` is tested separately against a throwaway directory of
empty decoy files named like the agency blanks (content is irrelevant to
resolution, which matches on filename only).
"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader
from pypdf.generic import DictionaryObject
from reportlab.pdfgen import canvas

from payette.output.form_fill import form_money, render_filled, write_filled
from payette.output.form_templates import (
    FORM_RL1,
    FORM_T4,
    FORM_T4_SUMMARY,
    resolve_template,
)

_YEAR_2025 = 2025

# ── form_money ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("7200.00"), "7200 00"),
        (Decimal("523.26"), "523 26"),
        (Decimal("0"), "0 00"),
        (Decimal("52000"), "52000 00"),
        (Decimal("12.5"), "12 50"),  # rounds/pads to two decimal places
        (Decimal("-5.00"), "-5 00"),  # negative sign kept, digits unaffected
    ],
)
def test_form_money(value: Decimal, expected: str) -> None:
    assert form_money(value) == expected


def test_form_money_never_takes_a_float() -> None:
    """The signature is Decimal-only; passing a bare float is a type error
    a caller should never make, but a Decimal built from a float-looking literal
    still renders correctly — this pins the Decimal-in/str-out contract."""
    assert form_money(Decimal("0.01")) == "0 01"
    assert isinstance(form_money(Decimal("1.00")), str)


# ── Synthetic fillable-PDF helper ───────────────────────────────────────────

# Names deliberately unlike the real forms' field names — these tests exercise
# the generic fill/merge engine, not any particular form's field map.
_FIELD_NAME = "Name"
_FIELD_AMOUNT = "Amount"
_FIELD_EXEMPT = "Exempt"


def _make_synthetic_template(path: Path) -> Path:
    """Write a synthetic 1-page fillable AcroForm PDF (no XFA) to ``path``.

    Two text fields and one checkbox — enough to exercise fill, merge, and
    checkbox-state round-tripping without depending on any real government
    form (which is Crown copyright, operator-supplied, and unavailable here).
    """
    c = canvas.Canvas(str(path), pagesize=(300, 200))
    form = c.acroForm
    form.textfield(name=_FIELD_NAME, tooltip="Name", x=10, y=150, width=200, height=20, value="")
    form.textfield(
        name=_FIELD_AMOUNT, tooltip="Amount", x=10, y=100, width=200, height=20, value=""
    )
    form.checkbox(name=_FIELD_EXEMPT, x=10, y=50, size=20, checked=False)
    c.showPage()
    c.save()
    return path


@pytest.fixture
def template(tmp_path: Path) -> Path:
    """A fresh synthetic fillable-PDF template for one test."""
    return _make_synthetic_template(tmp_path / "synthetic-template.pdf")


def _checkbox_on_state(template_path: Path) -> str:
    """Read the checkbox's on-state export value (reportlab always uses ``/Yes``,
    but this reads it from the template rather than hard-coding the constant)."""
    fields = PdfReader(str(template_path)).get_fields()
    assert fields is not None
    states = fields[_FIELD_EXEMPT]["/_States_"]
    (on_state,) = [state for state in states if state != "/Off"]
    return str(on_state)


def _annot_values(page: DictionaryObject) -> dict[str, str]:
    """Read ``{field_name: value}`` directly from a page's own widget annotations.

    ``PdfReader.get_fields()`` keys its result dict by field name across the
    *whole* document, so when two instances of the same template are merged
    (each with the identically-named fields ``Name``/``Amount``/``Exempt``),
    the dict collapses to the last page's values and hides the earlier ones.
    Reading each page's ``/Annots`` directly avoids that collapse and proves
    each instance's copy really kept its own baked-in values.
    """
    out: dict[str, str] = {}
    for annot in page.get("/Annots", []) or []:
        obj = annot.get_object()
        name = obj.get("/T")
        if name is not None:
            out[str(name)] = str(obj.get("/V", ""))
    return out


# ── render_filled / write_filled ────────────────────────────────────────────


def test_fill_one_instance_round_trips_values(template: Path) -> None:
    data = render_filled(
        template, [{_FIELD_NAME: "Alice", _FIELD_AMOUNT: "100 00"}], strip_xfa=True
    )
    fields = PdfReader(BytesIO(data)).get_fields()
    assert fields is not None
    assert fields[_FIELD_NAME]["/V"] == "Alice"
    assert fields[_FIELD_AMOUNT]["/V"] == "100 00"


def test_fill_two_instances_doubles_page_count_and_keeps_distinct_values(
    template: Path,
) -> None:
    template_pages = len(PdfReader(str(template)).pages)

    data = render_filled(
        template,
        [
            {_FIELD_NAME: "Alice", _FIELD_AMOUNT: "100 00"},
            {_FIELD_NAME: "Bob", _FIELD_AMOUNT: "200 00"},
        ],
        strip_xfa=True,
    )
    reader = PdfReader(BytesIO(data))
    assert len(reader.pages) == template_pages * 2

    page_values = [_annot_values(page) for page in reader.pages]
    assert page_values[0][_FIELD_NAME] == "Alice"
    assert page_values[0][_FIELD_AMOUNT] == "100 00"
    assert page_values[1][_FIELD_NAME] == "Bob"
    assert page_values[1][_FIELD_AMOUNT] == "200 00"

    # Both instances' distinct values genuinely survive the merge (not just the
    # last one written) — belt-and-suspenders on top of the per-page check above.
    all_values = {v for page in page_values for v in page.values()}
    assert {"Alice", "100 00", "Bob", "200 00"} <= all_values


def test_render_filled_empty_instances_raises(template: Path) -> None:
    with pytest.raises(ValueError, match="No instances"):
        render_filled(template, [], strip_xfa=True)


def test_render_filled_empty_instances_raises_before_touching_template() -> None:
    """The empty-instances guard fires even for a template path that doesn't
    exist — proving the check happens first, not as a side effect of a failed
    read (mirrors the source's early ``if not instances: raise`` guard)."""
    with pytest.raises(ValueError, match="No instances"):
        render_filled(Path("does-not-exist.pdf"), [], strip_xfa=True)


def test_strip_xfa_true_on_plain_acroform_is_harmless(template: Path) -> None:
    """The synthetic template has no ``/XFA`` entry at all; asking to strip it
    anyway must not error and must still fill correctly."""
    data = render_filled(template, [{_FIELD_NAME: "Carol"}], strip_xfa=True)
    fields = PdfReader(BytesIO(data)).get_fields()
    assert fields is not None
    assert fields[_FIELD_NAME]["/V"] == "Carol"


def test_unknown_field_name_in_instance_is_ignored(template: Path) -> None:
    data = render_filled(
        template,
        [{_FIELD_NAME: "Dana", "DoesNotExistOnTemplate": "whatever"}],
        strip_xfa=True,
    )
    fields = PdfReader(BytesIO(data)).get_fields()
    assert fields is not None
    assert fields[_FIELD_NAME]["/V"] == "Dana"
    assert "DoesNotExistOnTemplate" not in fields


def test_checkbox_on_state_round_trips_checked(template: Path) -> None:
    on_state = _checkbox_on_state(template)
    data = render_filled(template, [{_FIELD_EXEMPT: on_state}], strip_xfa=True)
    fields = PdfReader(BytesIO(data)).get_fields()
    assert fields is not None
    assert fields[_FIELD_EXEMPT]["/V"] == on_state


def test_checkbox_defaults_to_off_when_not_set(template: Path) -> None:
    data = render_filled(template, [{_FIELD_NAME: "Eve"}], strip_xfa=True)
    fields = PdfReader(BytesIO(data)).get_fields()
    assert fields is not None
    assert fields[_FIELD_EXEMPT]["/V"] == "/Off"


def test_write_filled_writes_merged_pdf_to_out_path(template: Path, tmp_path: Path) -> None:
    out_path = tmp_path / "filled.pdf"
    result = write_filled(template, [{_FIELD_NAME: "Frank"}], out_path, strip_xfa=True)
    assert result == out_path
    assert out_path.exists()
    fields = PdfReader(str(out_path)).get_fields()
    assert fields is not None
    assert fields[_FIELD_NAME]["/V"] == "Frank"


# ── resolve_template ─────────────────────────────────────────────────────────


def _touch(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_bytes(b"")
    return path


class TestResolveTemplate:
    """Filename-pattern resolution against a throwaway directory of decoys.

    Content is irrelevant to resolution (filename-only matching), so the
    fixture files are empty — no synthetic-PDF machinery needed here.
    """

    def test_resolves_t4_by_agency_filename(self, tmp_path: Path) -> None:
        t4 = _touch(tmp_path, "t4-fill-25e.pdf")
        _touch(tmp_path, "t4sum-fill-25e.pdf")
        _touch(tmp_path, "spec.xsd")

        assert resolve_template(FORM_T4, tax_year=_YEAR_2025, templates_dir=tmp_path) == t4

    def test_resolves_t4_summary_by_agency_filename(self, tmp_path: Path) -> None:
        _touch(tmp_path, "t4-fill-25e.pdf")
        t4sum = _touch(tmp_path, "t4sum-fill-25e.pdf")

        assert (
            resolve_template(FORM_T4_SUMMARY, tax_year=_YEAR_2025, templates_dir=tmp_path) == t4sum
        )

    def test_resolves_rl1_by_agency_filename(self, tmp_path: Path) -> None:
        rl1 = _touch(tmp_path, "rl-1(2025-10)dxi.pdf")
        _touch(tmp_path, "readme.txt")

        assert resolve_template(FORM_RL1, tax_year=_YEAR_2025, templates_dir=tmp_path) == rl1

    def test_form_t4_does_not_resolve_to_the_t4_summary_file(self, tmp_path: Path) -> None:
        """The T4 pattern must not swallow the ``t4sum`` blank (own §26 rule)."""
        t4sum = _touch(tmp_path, "t4sum-fill-25e.pdf")

        assert resolve_template(FORM_T4, tax_year=_YEAR_2025, templates_dir=tmp_path) is None
        assert (
            resolve_template(FORM_T4_SUMMARY, tax_year=_YEAR_2025, templates_dir=tmp_path) == t4sum
        )

    def test_no_matching_file_returns_none(self, tmp_path: Path) -> None:
        _touch(tmp_path, "unrelated-document.pdf")
        _touch(tmp_path, "notes.xsd")

        assert resolve_template(FORM_T4, tax_year=_YEAR_2025, templates_dir=tmp_path) is None

    def test_empty_directory_returns_none(self, tmp_path: Path) -> None:
        assert resolve_template(FORM_RL1, tax_year=_YEAR_2025, templates_dir=tmp_path) is None

    def test_missing_directory_returns_none(self, tmp_path: Path) -> None:
        assert (
            resolve_template(
                FORM_T4, tax_year=_YEAR_2025, templates_dir=tmp_path / "does-not-exist"
            )
            is None
        )

    def test_prefers_the_blank_coded_for_the_tax_year(self, tmp_path: Path) -> None:
        _touch(tmp_path, "t4-fill-25e.pdf")
        t4_2026 = _touch(tmp_path, "t4-fill-26e.pdf")

        assert resolve_template(FORM_T4, tax_year=2026, templates_dir=tmp_path) == t4_2026

    def test_never_uses_a_blank_coded_for_another_year(self, tmp_path: Path) -> None:
        _touch(tmp_path, "t4-fill-25e.pdf")
        _touch(tmp_path, "rl-1(2025-10)dxi.pdf")

        assert resolve_template(FORM_T4, tax_year=2026, templates_dir=tmp_path) is None
        assert resolve_template(FORM_RL1, tax_year=2026, templates_dir=tmp_path) is None

    def test_year_subfolder_wins_over_the_top_level(self, tmp_path: Path) -> None:
        _touch(tmp_path, "t4-fill-26e.pdf")
        (tmp_path / "2026").mkdir()
        in_folder = _touch(tmp_path / "2026", "t4.pdf")

        assert resolve_template(FORM_T4, tax_year=2026, templates_dir=tmp_path) == in_folder

    def test_rq_year_code_selects_the_rl1_blank(self, tmp_path: Path) -> None:
        _touch(tmp_path, "RL-1(2025-10)DXI.pdf")
        rl1_2026 = _touch(tmp_path, "RL-1(2026-10)DXI.pdf")

        assert resolve_template(FORM_RL1, tax_year=2026, templates_dir=tmp_path) == rl1_2026

    def test_resolution_is_case_insensitive(self, tmp_path: Path) -> None:
        t4 = _touch(tmp_path, "T4-FILL-25E.PDF")

        assert resolve_template(FORM_T4, tax_year=_YEAR_2025, templates_dir=tmp_path) == t4
