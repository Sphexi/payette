"""pytest-qt tests for the remittance tracker view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.views.remittance_view.RemittanceView` through its real
widgets — year/frequency selectors, the period table, the mark-remitted action,
and CSV export — against the isolated migrated test database. Blocking dialogs
(message boxes, the save-file picker) are patched to no-ops.
"""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.models import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import (
    QUARTERLY,
    THRESHOLD_2,
    create_employee,
    list_remittances,
    save_employer,
)
from payette.services.payruns import insert_pay_line
from payette.ui.views import RemittanceView
from payette.ui.views import remittance_view as remittance_view_module


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jane",
            last_name="Doe",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("1000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
        ),
        db_path=initialized_db,
    )
    assert employee.id is not None
    return employee.id


def _add_finalized_native_run(
    db_path: Path, employee_id: int, *, pay_date: date, origin: str = "native"
) -> None:
    """Insert a finalized run with one representative line (native by default).

    Imported lines carry no employer-side amounts, mirroring imports.py.
    """
    native = origin == "native"
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    12,
                    origin,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            assert run_id is not None
            insert_pay_line(
                conn,
                PayLine(
                    pay_run_id=run_id,
                    employee_id=employee_id,
                    origin=origin,
                    gross=Decimal("1000.00"),
                    federal_tax=Decimal("100.00"),
                    provincial_tax=Decimal("50.00"),
                    cpp=Decimal("55.00"),
                    cpp2=Decimal("0.00"),
                    ei=Decimal("16.00"),
                    net=Decimal("779.00"),
                    employer_cpp=Decimal("55.00") if native else Decimal("0"),
                    employer_cpp2=Decimal("0.00"),
                    employer_ei=Decimal("22.40") if native else Decimal("0"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment="ON",
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def test_view_populates_monthly_periods(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 2, 15))

    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)

    assert view._model.rowCount() == 2
    assert view._model.item(0, 0).text() == "2026-01"
    # Feb 15 2026 is a Sunday, so the Jan due date rolls to Mon Feb 16.
    assert view._model.item(0, 1).text() == "2026-02-16"  # due date
    assert view._model.item(0, 6).text() == "298.40"  # total owed
    assert view._model.item(0, 8).text() == "pending"  # status


def test_include_imported_checkbox_toggles_totals(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    """G2 #3: the Include-imported checkbox (off by default) re-refreshes with
    imported entries when ticked."""
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_finalized_native_run(
        initialized_db, employee_id, pay_date=date(2026, 1, 20), origin="imported"
    )

    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    # Default (unchecked): imported excluded — native line only.
    assert not view.include_imported_check.isChecked()
    assert view._model.rowCount() == 1
    assert view._model.item(0, 6).text() == "298.40"

    # Tick: the imported line's employee-side figures (221.00) are added.
    view.include_imported_check.setChecked(True)
    assert view._model.item(0, 6).text() == "519.40"  # 298.40 + 221.00


def test_frequency_switch_regroups_to_quarter(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 2, 15))
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 15))

    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 3  # monthly default

    quarterly_index = view.frequency_combo.findData(QUARTERLY)
    view.frequency_combo.setCurrentIndex(quarterly_index)

    assert view._model.rowCount() == 1
    assert view._model.item(0, 0).text() == "2026-Q1"
    assert view._model.item(0, 6).text() == "895.20"  # 3 x 298.40


def test_mark_remitted_updates_status_and_persists(
    initialized_db: Path, employee_id: int, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    monkeypatch.setattr(
        remittance_view_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )

    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    view.table.selectRow(0)
    view.mark_remitted_button.click()

    assert view._model.item(0, 8).text() == "remitted"
    assert list_remittances(2026, db_path=initialized_db)[0].status == "remitted"


def test_mark_without_selection_shows_message(
    initialized_db: Path, employee_id: int, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    calls: list[str] = []
    monkeypatch.setattr(
        remittance_view_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: calls.append("info") or QMessageBox.StandardButton.Ok),
    )

    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    view.table.clearSelection()
    view.mark_remitted_button.click()

    assert calls == ["info"]
    # Status unchanged.
    assert list_remittances(2026, db_path=initialized_db)[0].status == "pending"


def test_export_csv_writes_period_rows(
    initialized_db: Path,
    employee_id: int,
    qtbot: QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    out_path = tmp_path / "remit.csv"
    monkeypatch.setattr(
        remittance_view_module.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out_path), "CSV files (*.csv)")),
    )
    monkeypatch.setattr(
        remittance_view_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )

    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    view.export_button.click()

    assert out_path.exists()
    with out_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0][0] == "Period"
    assert rows[1][0] == "2026-01"
    assert rows[1][2] == "150.00"  # income tax
    assert rows[1][9] == "298.40"  # total owed


def test_default_frequency_from_employer_remitter_type(initialized_db: Path, qtbot: QtBot) -> None:
    save_employer(
        Employer(legal_name="Acme Co", remitter_type="quarterly"),
        db_path=initialized_db,
    )
    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view.frequency_combo.currentData() == QUARTERLY


def test_default_frequency_reflects_accelerated_remitter(
    initialized_db: Path, qtbot: QtBot
) -> None:
    # An accelerated remitter type now resolves to its tier, so the view
    # pre-selects Threshold 2 rather than falling back to monthly.
    save_employer(
        Employer(legal_name="Acme Co", remitter_type="Threshold 2"),
        db_path=initialized_db,
    )
    view = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view.frequency_combo.currentData() == THRESHOLD_2
