"""pytest-qt tests for the Revenu Québec remittance tracker view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.views.rq_remittance_view.RqRemittanceView` through its
real widgets — year/frequency selectors, the period table, the mark-remitted
action, CSV export, and the FSS-unset note — against the isolated migrated test
database. Blocking dialogs (message boxes, the save-file picker) are patched to
no-ops.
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
from payette.models import AppSettings, Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import (
    create_employee,
    list_rq_remittances,
    save_app_settings,
    save_employer,
)
from payette.services.payruns import insert_pay_line
from payette.ui.views import RqRemittanceView
from payette.ui.views import rq_remittance_view as rq_view_module

_LINE_TOTAL_NO_FSS = Decimal("256.32")


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jean",
            last_name="Tremblay",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="QC",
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


def _add_run(
    db_path: Path,
    employee_id: int,
    *,
    pay_date: date,
    province: str = "QC",
    origin: str = "native",
) -> None:
    """Insert a finalized QC run with one representative line (native by default).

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
                    federal_tax=Decimal("90.00"),
                    provincial_tax=Decimal("120.00"),
                    cpp=Decimal("63.00"),
                    cpp2=Decimal("0.00"),
                    ei=Decimal("13.00"),
                    net=Decimal("799.70"),
                    qpip=Decimal("4.30"),
                    employer_qpip=Decimal("6.02") if native else Decimal("0"),
                    employer_cpp=Decimal("63.00") if native else Decimal("0"),
                    employer_cpp2=Decimal("0.00"),
                    employer_ei=Decimal("18.20") if native else Decimal("0"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment=province,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def test_view_populates_monthly_periods(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 2, 15))

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)

    assert view._model.rowCount() == 2
    assert view._model.item(0, 0).text() == "2026-01"
    # Feb 15 2026 is a Sunday → the Jan due date rolls to Mon Feb 16.
    assert view._model.item(0, 1).text() == "2026-02-16"
    assert view._model.item(0, 2).text() == "120.00"  # Québec tax
    assert view._model.item(0, 6).text() == "0.00"  # FSS (no rate set)
    assert view._model.item(0, 7).text() == "256.32"  # total owed
    assert view._model.item(0, 9).text() == "pending"


def test_include_imported_checkbox_toggles_totals(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    """The Include-imported checkbox (off by default) re-refreshes
    with imported QC entries when ticked."""
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 20), origin="imported")

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    # Default (unchecked): imported excluded — native line only.
    assert not view.include_imported_check.isChecked()
    assert view._model.rowCount() == 1
    assert view._model.item(0, 7).text() == "256.32"

    # Tick: the imported QC line adds 250.30 (employer QPP matched, no employer QPIP).
    view.include_imported_check.setChecked(True)
    assert view._model.item(0, 7).text() == "506.62"  # 256.32 + 250.30


def test_non_quebec_lines_absent_from_view(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15), province="ON")
    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 0


def test_fss_note_shown_when_rate_unset(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert "set your fss rate" in view._note.text().lower()


def test_fss_note_hidden_and_applied_when_rate_set(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    save_app_settings(AppSettings(fss_rate=Decimal("1.65")), db_path=initialized_db)
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)

    assert "set your fss rate" not in view._note.text().lower()
    assert view._model.item(0, 6).text() == "16.50"  # 1.65% of 1000.00
    assert view._model.item(0, 7).text() == "272.82"  # 256.32 + 16.50


def test_frequency_switch_regroups_to_quarter(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 2, 15))
    _add_run(initialized_db, employee_id, pay_date=date(2026, 3, 15))

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 3  # monthly default

    quarterly_index = view.frequency_combo.findData(rq_view_module.QUARTERLY)
    view.frequency_combo.setCurrentIndex(quarterly_index)

    assert view._model.rowCount() == 1
    assert view._model.item(0, 0).text() == "2026-Q1"
    assert view._model.item(0, 7).text() == "768.96"  # 3 x 256.32


def test_mark_remitted_updates_status_and_persists(
    initialized_db: Path, employee_id: int, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    monkeypatch.setattr(
        rq_view_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    view.table.selectRow(0)
    view.mark_remitted_button.click()

    assert view._model.item(0, 9).text() == "remitted"
    assert list_rq_remittances(2026, db_path=initialized_db)[0].status == "remitted"


def test_mark_without_selection_shows_message(
    initialized_db: Path, employee_id: int, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    calls: list[str] = []
    monkeypatch.setattr(
        rq_view_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: calls.append("info") or QMessageBox.StandardButton.Ok),
    )

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    view.table.clearSelection()
    view.mark_remitted_button.click()

    assert calls == ["info"]
    assert list_rq_remittances(2026, db_path=initialized_db)[0].status == "pending"


def test_default_frequency_from_employer_rq_remitter_type(
    initialized_db: Path, qtbot: QtBot
) -> None:
    save_employer(
        Employer(legal_name="Acme Québec", rq_remitter_type="twice-monthly"),
        db_path=initialized_db,
    )
    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view.frequency_combo.currentData() == rq_view_module.TWICE_MONTHLY


def test_export_csv_writes_period_rows(
    initialized_db: Path,
    employee_id: int,
    qtbot: QtBot,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))
    out_path = tmp_path / "rq-remit.csv"
    monkeypatch.setattr(
        rq_view_module.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out_path), "CSV files (*.csv)")),
    )
    monkeypatch.setattr(
        rq_view_module.QMessageBox,
        "information",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok),
    )

    view = RqRemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(view)
    view.export_button.click()

    assert out_path.exists()
    with out_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows[0][0] == "Period"
    assert rows[1][0] == "2026-01"
    assert rows[1][2] == "120.00"  # Québec income tax
    assert rows[1][10] == "256.32"  # total owed
