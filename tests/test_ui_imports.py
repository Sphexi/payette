"""pytest-qt tests for the import dialogs.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives the real widgets of the manual-entry dialog (live net computation +
save), the file-import dialog (worker-thread parse, error report, and import),
and the draft-completion editor (split + finalize) against the isolated migrated
test database. Blocking message boxes are patched to no-ops.
"""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.imports.csv_importer import TEMPLATE_COLUMNS
from payette.models import Employee
from payette.models.imports import ImportedLineInput
from payette.services import (
    batch_status,
    create_employee,
    create_import_batch,
    list_import_batches,
    ytd_totals,
)
from payette.ui.dialogs import CompleteImportDialog, ImportFileDialog, ManualImportDialog
from payette.ui.dialogs import complete_import_dialog as complete_mod
from payette.ui.dialogs import import_file_dialog as import_mod
from payette.ui.dialogs import manual_import_dialog as manual_mod

# Manual-entry column indices (mirroring manual_import_dialog).
# Column indices in ManualImportDialog (Net moved to 14 after the box-46/group-RRSP
# columns were added).
_M_GROSS, _M_FED, _M_PROV, _M_CPP, _M_EI, _M_NET = 2, 4, 5, 6, 8, 14
# Complete-editor column indices (mirroring complete_import_dialog).
_C_FED, _C_PROV, _C_CPP, _C_EI, _C_BALANCE = 4, 5, 6, 8, 13


@pytest.fixture(autouse=True)
def _quiet_message_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch modal message boxes across the import dialogs so nothing blocks."""
    for module in (manual_mod, import_mod, complete_mod):
        monkeypatch.setattr(
            module.QMessageBox,
            "information",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
        )
        monkeypatch.setattr(
            module.QMessageBox,
            "warning",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
        )
        monkeypatch.setattr(
            module.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
        )


def _employee(initialized_db: Path, number: str = "E001") -> int:
    emp = create_employee(
        Employee(
            employee_number=number,
            first_name="Jane",
            last_name="Doe",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("2000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
        ),
        db_path=initialized_db,
    )
    assert emp.id is not None
    return emp.id


class TestManualImportDialog:
    def test_net_is_computed_live_and_save_creates_batch(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        _employee(initialized_db)
        dialog = ManualImportDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog._model.rowCount() == 1

        dialog._model.item(0, _M_GROSS).setText("2000.00")
        dialog._model.item(0, _M_FED).setText("300.00")
        dialog._model.item(0, _M_PROV).setText("100.00")
        dialog._model.item(0, _M_CPP).setText("110.00")
        dialog._model.item(0, _M_EI).setText("30.00")
        # Net = 2000 - (300+100+110+30) = 1460.00, computed live.
        assert dialog._model.item(0, _M_NET).text() == "1460.00"

        dialog._on_save()
        batches = list_import_batches(db_path=initialized_db)
        assert len(batches) == 1
        assert batches[0].source == "manual"
        assert batches[0].row_count == 1

    def test_blank_rows_are_skipped(self, qtbot: QtBot, initialized_db: Path) -> None:
        _employee(initialized_db)
        dialog = ManualImportDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        # No amounts entered -> nothing to import.
        dialog._on_save()
        assert list_import_batches(db_path=initialized_db) == []


class TestImportFileDialog:
    def _write_csv(self, path: Path, rows: list[list[str]]) -> None:
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(TEMPLATE_COLUMNS)
            writer.writerows(rows)

    def test_csv_parse_and_import(self, qtbot: QtBot, initialized_db: Path, tmp_path: Path) -> None:
        _employee(initialized_db)
        csv_path = tmp_path / "in.csv"
        self._write_csv(
            csv_path,
            [
                [
                    "E001",
                    "2026-01-31",
                    "2000.00",
                    "300.00",
                    "100.00",
                    "110.00",
                    "0",
                    "30.00",
                    "0",
                    "0",
                    "0",
                    "1460.00",
                ]
            ],
        )
        dialog = ImportFileDialog("csv", db_path=initialized_db)
        qtbot.addWidget(dialog)
        with qtbot.waitSignal(dialog.parseFinished, timeout=5000):
            dialog.load_file(csv_path)

        assert dialog.import_button.isEnabled()
        assert dialog.errors_model.rowCount() == 0

        dialog._on_import()
        batches = list_import_batches(db_path=initialized_db)
        assert len(batches) == 1
        assert batches[0].source == "csv"
        assert batch_status(batches[0].id, db_path=initialized_db) == "finalized"  # type: ignore[arg-type]

    def test_error_report_lists_bad_rows_and_blocks_import(
        self, qtbot: QtBot, initialized_db: Path, tmp_path: Path
    ) -> None:
        _employee(initialized_db)
        csv_path = tmp_path / "bad.csv"
        self._write_csv(
            csv_path,
            [["NOPE", "2026-01-31", "2000.00", "0", "0", "0", "0", "0", "0", "0", "0", "2000.00"]],
        )
        dialog = ImportFileDialog("csv", db_path=initialized_db)
        qtbot.addWidget(dialog)
        with qtbot.waitSignal(dialog.parseFinished, timeout=5000):
            dialog.load_file(csv_path)

        assert dialog.errors_model.rowCount() == 1
        assert dialog.errors_model.item(0, 0).text() == "2"  # row number
        assert not dialog.import_button.isEnabled()
        dialog._on_import()  # no-op while there are errors
        assert list_import_batches(db_path=initialized_db) == []


class TestCompleteImportDialog:
    def _draft_batch(self, initialized_db: Path, employee_id: int) -> int:
        batch = create_import_batch(
            source="quickbooks",
            tax_year=2026,
            lines=[
                ImportedLineInput(
                    employee_id=employee_id,
                    pay_date=date(2026, 1, 31),
                    gross=Decimal("2000.00"),
                    federal_tax=Decimal("540.00"),
                    net=Decimal("1460.00"),
                )
            ],
            finalize=False,
            db_path=initialized_db,
        )
        assert batch.id is not None
        return batch.id

    def test_split_balances_and_finalize_feeds_ytd(
        self, qtbot: QtBot, initialized_db: Path
    ) -> None:
        employee_id = _employee(initialized_db)
        batch_id = self._draft_batch(initialized_db, employee_id)

        dialog = CompleteImportDialog(batch_id, db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog._model.rowCount() == 1
        assert dialog._model.item(0, _C_BALANCE).text() == "OK"  # 540 lump reconciles

        # Re-split 540 into 300/100/110/30; net unchanged, balance stays OK.
        dialog._model.item(0, _C_FED).setText("300.00")
        dialog._model.item(0, _C_PROV).setText("100.00")
        dialog._model.item(0, _C_CPP).setText("110.00")
        dialog._model.item(0, _C_EI).setText("30.00")
        assert dialog._model.item(0, _C_BALANCE).text() == "OK"

        dialog._on_finalize()
        assert batch_status(batch_id, db_path=initialized_db) == "finalized"
        totals = ytd_totals(employee_id, 2026, date(2026, 6, 1), db_path=initialized_db)
        assert totals.cpp == Decimal("110.00")

    def test_unbalanced_split_blocks_finalize(self, qtbot: QtBot, initialized_db: Path) -> None:
        employee_id = _employee(initialized_db)
        batch_id = self._draft_batch(initialized_db, employee_id)

        dialog = CompleteImportDialog(batch_id, db_path=initialized_db)
        qtbot.addWidget(dialog)
        # Reduce federal tax so the split no longer sums to net.
        dialog._model.item(0, _C_CPP).setText("50.00")  # now 540+50 = 590 != 540
        assert dialog._model.item(0, _C_BALANCE).text() != "OK"

        dialog._on_finalize()
        # Still draft: the unbalanced split was refused.
        assert batch_status(batch_id, db_path=initialized_db) == "draft"
