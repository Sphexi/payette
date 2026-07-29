"""pytest-qt tests for the taxable-benefit entry dialog.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.dialogs.benefit_entry_dialog.BenefitEntryDialog`
through its real widgets — the type dropdown (restricted to the two shipped
:class:`~payette.models.benefit.BenefitType` values), the amount fields, and the
Add/Remove/OK/Cancel actions. Blocking warning boxes are patched to no-ops.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.models.benefit import BenefitInput, BenefitType
from payette.ui.dialogs import benefit_entry_dialog as bed
from payette.ui.dialogs.benefit_entry_dialog import BenefitEntryDialog


def test_type_dropdown_offers_exactly_the_two_allowed_types(qtbot: QtBot) -> None:
    dialog = BenefitEntryDialog()
    qtbot.addWidget(dialog)
    row = dialog.add_benefit_row()

    offered = {row.type_combo.itemData(i) for i in range(row.type_combo.count())}
    assert offered == {BenefitType.AUTOMOBILE, BenefitType.HOUSING_BOARD_LODGING}


def test_add_row_and_accept_returns_expected_benefits(qtbot: QtBot) -> None:
    dialog = BenefitEntryDialog()
    qtbot.addWidget(dialog)
    row = dialog.add_benefit_row()
    # Pick housing/board & lodging and enter an amount.
    index = row.type_combo.findData(BenefitType.HOUSING_BOARD_LODGING)
    row.type_combo.setCurrentIndex(index)
    row.amount_field.setText("750.00")

    dialog._on_accept()

    assert dialog.result() == int(dialog.DialogCode.Accepted)
    assert dialog.benefits() == [
        BenefitInput(benefit_type=BenefitType.HOUSING_BOARD_LODGING, amount=Decimal("750.00"))
    ]


def test_seeded_benefits_prefill_rows(qtbot: QtBot) -> None:
    seed = [BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("1200.00"))]
    dialog = BenefitEntryDialog(benefits=seed)
    qtbot.addWidget(dialog)

    assert len(dialog._rows) == 1
    row = dialog._rows[0]
    assert row.benefit_type() == BenefitType.AUTOMOBILE
    assert row.amount_field.value() == Decimal("1200.00")


def test_blank_rows_are_skipped(qtbot: QtBot) -> None:
    dialog = BenefitEntryDialog()
    qtbot.addWidget(dialog)
    filled = dialog.add_benefit_row()
    filled.amount_field.setText("100.00")
    dialog.add_benefit_row()  # left blank

    dialog._on_accept()

    assert dialog.benefits() == [
        BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("100.00"))
    ]


def test_negative_amount_is_rejected(qtbot: QtBot, monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(
        bed.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(str(a[2])) or QMessageBox.StandardButton.Ok),
    )
    dialog = BenefitEntryDialog()
    qtbot.addWidget(dialog)
    row = dialog.add_benefit_row()
    # setText bypasses the money field's positive-only input mask, so a negative
    # reaches BenefitInput's validator (which must reject it).
    row.amount_field.setText("-5.00")

    dialog._on_accept()

    assert len(warnings) == 1
    assert dialog.result() != int(dialog.DialogCode.Accepted)
    assert dialog.benefits() == []


def test_remove_row_drops_it(qtbot: QtBot) -> None:
    dialog = BenefitEntryDialog()
    qtbot.addWidget(dialog)
    first = dialog.add_benefit_row()
    second = dialog.add_benefit_row()
    second.amount_field.setText("42.00")

    dialog.remove_row(first)

    assert dialog._rows == [second]
    dialog._on_accept()
    assert dialog.benefits() == [
        BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("42.00"))
    ]


def test_cancel_returns_no_benefits(qtbot: QtBot) -> None:
    dialog = BenefitEntryDialog()
    qtbot.addWidget(dialog)
    row = dialog.add_benefit_row()
    row.amount_field.setText("999.00")

    dialog.reject()

    # Cancel never runs _on_accept, so the collected list stays empty (the caller
    # keeps the employee's prior benefits).
    assert dialog.benefits() == []
