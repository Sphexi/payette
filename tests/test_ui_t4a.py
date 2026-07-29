"""pytest-qt tests for the year-end T4A view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.views.t4a_view.T4AView` and its slip-entry dialog
through their real widgets — add / edit / delete and the worker-backed generate
actions (the generators patched to lightweight stubs, blocking dialogs patched
out).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.models.employer import Employer
from payette.models.t4a import RECIPIENT_BUSINESS, RECIPIENT_INDIVIDUAL, T4ASlip
from payette.services import create_t4a_slip, list_t4a_slips, save_employer
from payette.ui.views import T4AView
from payette.ui.views import t4a_view as tv

TAX_YEAR = 2025


def _individual() -> T4ASlip:
    return T4ASlip(
        tax_year=TAX_YEAR,
        recipient_type="individual",
        recipient_last_name="Smith",
        recipient_first_name="John",
        recipient_sin="046454286",
        box_048_fees_for_services=Decimal("5000.00"),
    )


def _seed_employer(db_path: Path) -> None:
    save_employer(
        Employer(
            legal_name="Acme Widgets Ltd",
            operating_name="Acme Widgets",
            rp_account="123456789RP0001",
            contact_name="Jane Manager",
            contact_email="payroll@acme.example",
            contact_phone="(613) 555-1234",
        ),
        db_path=db_path,
    )


def test_table_loads_stored_slips(initialized_db: Path, qtbot: QtBot) -> None:
    create_t4a_slip(_individual(), db_path=initialized_db)
    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 1
    assert view._model.item(0, 0).text().startswith("Smith")
    fees_col = tv._HEADERS.index("Box 048 (fees)")
    assert view._model.item(0, fees_col).text() == "5,000.00"


def test_add_individual_via_dialog(initialized_db: Path, qtbot: QtBot) -> None:
    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)

    dialog = tv._T4ASlipDialog(view, tax_year=TAX_YEAR)
    qtbot.addWidget(dialog)
    dialog.type_combo.setCurrentIndex(dialog.type_combo.findData(RECIPIENT_INDIVIDUAL))
    dialog.last_name.setText("Doe")
    dialog.first_name.setText("Jane")
    dialog.sin.setText("046454286")
    dialog.box_048.set_value(Decimal("4200.00"))
    slip = dialog.result_slip()
    assert slip.recipient_type == "individual"
    assert slip.recipient_last_name == "Doe"
    assert slip.box_048_fees_for_services == Decimal("4200.00")

    create_t4a_slip(slip, db_path=initialized_db)
    view.reload()
    assert view._model.rowCount() == 1


def test_dialog_business_hides_individual_fields(initialized_db: Path, qtbot: QtBot) -> None:
    dialog = tv._T4ASlipDialog(None, tax_year=TAX_YEAR)
    qtbot.addWidget(dialog)
    dialog.type_combo.setCurrentIndex(dialog.type_combo.findData(RECIPIENT_BUSINESS))
    # The window is never shown (offscreen), so check the explicit hide state.
    assert dialog.sin.isHidden()
    assert not dialog.bn.isHidden()
    dialog.business_name.setText("Contractor Co")
    dialog.bn.setText("987654321RC0001")
    dialog.box_020.set_value(Decimal("9000.00"))
    slip = dialog.result_slip()
    assert slip.recipient_type == "business"
    assert slip.recipient_bn == "987654321RC0001"
    assert slip.recipient_sin is None


def test_edit_updates_slip(
    initialized_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    slip_id = create_t4a_slip(_individual(), db_path=initialized_db)
    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    view.table.selectRow(0)

    # Drive the edit dialog to accept with a changed amount.
    def fake_exec(self: object) -> int:
        dialog = self  # the _T4ASlipDialog instance
        dialog.box_048.set_value(Decimal("7777.00"))  # type: ignore[attr-defined]
        return int(tv.QDialog.DialogCode.Accepted)

    monkeypatch.setattr(tv._T4ASlipDialog, "exec", fake_exec)
    view._on_edit()

    updated = next(s for s in list_t4a_slips(TAX_YEAR, db_path=initialized_db) if s.id == slip_id)
    assert updated.box_048_fees_for_services == Decimal("7777.00")


def test_delete_removes_slip(
    initialized_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    create_t4a_slip(_individual(), db_path=initialized_db)
    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    view.table.selectRow(0)
    monkeypatch.setattr(
        tv.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
    )
    view._on_delete()
    assert view._model.rowCount() == 0
    assert list_t4a_slips(TAX_YEAR, db_path=initialized_db) == []


def test_generate_xml_dispatches(
    initialized_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_employer(initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    calls: list[tuple[int, str]] = []

    def fake_xml(tax_year: int, out_path: object, **kw: object) -> Path:
        calls.append((tax_year, str(out_path)))
        Path(str(out_path)).write_bytes(b"<?xml version='1.0'?><Submission/>")
        return Path(str(out_path))

    out = tmp_path / "t4a.xml"
    monkeypatch.setattr(tv, "generate_t4a_xml", fake_xml)
    monkeypatch.setattr(
        tv.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out), "XML files (*.xml)")),
    )
    monkeypatch.setattr(
        tv.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )

    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    view.xml_button.click()

    qtbot.waitUntil(lambda: len(calls) == 1, timeout=3000)
    assert calls[0][0] == TAX_YEAR


def test_generate_error_shows_warning(
    initialized_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []

    def boom(*a: object, **k: object) -> Path:
        raise RuntimeError("no employer profile")

    monkeypatch.setattr(tv, "generate_t4a_slips_pdf", boom)
    monkeypatch.setattr(
        tv.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(tmp_path / "s.pdf"), "PDF files (*.pdf)")),
    )
    monkeypatch.setattr(
        tv.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(str(a[2])) or QMessageBox.StandardButton.Ok),
    )

    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    view.slips_pdf_button.click()

    qtbot.waitUntil(lambda: len(warnings) == 1, timeout=3000)
    assert "no employer profile" in warnings[0]
