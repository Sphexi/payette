"""pytest-qt tests for the report views and export picker.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives each :class:`~payette.ui.views.reports.base.ReportDialog` subclass through
its real widgets — filter controls, the shared table model, and the uniform
export picker — against the isolated migrated test database. Blocking dialogs
(message boxes, the format picker, the save-file picker) are patched so the suite
never waits on user input.

Coverage:

* Every report dialog opens and populates its table without error on a seeded DB.
* The format picker offers only the report's applicable formats — IIF present for
  the journal, absent for the roster.
* A journal export writes a real CSV and XLSX file through the worker path.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.models import Employee
from payette.models.payrun import PayLine
from payette.output.reports import (
    FORMAT_CSV,
    FORMAT_IIF,
    FORMAT_PDF,
    FORMAT_XLSX,
    journal_table,
    roster_table,
)
from payette.services import create_employee, employee_roster, payroll_journal
from payette.services.payruns import insert_pay_line
from payette.ui.views.reports import (
    CostOfLabourReportDialog,
    EmployeeDetailReportDialog,
    GeneralLedgerReportDialog,
    JournalReportDialog,
    PayrollSummaryReportDialog,
    RegisterReportDialog,
    RemittanceRecapReportDialog,
    RosterReportDialog,
    T4ReconciliationReportDialog,
    TrialBalanceReportDialog,
)
from payette.ui.views.reports.report_table_widget import FormatPickerDialog

_TAX_YEAR = 2026


@pytest.fixture(autouse=True)
def _silence_message_boxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the report dialogs' blocking QMessageBox calls to no-ops.

    The T4-reconciliation dialog pops an informational box when CRA maximums are
    unavailable (a fresh test DB); export pops a question box. Neither should
    block the headless suite.
    """
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    )
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
    )
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
    )


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    """Create one active salaried employee and return its id."""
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


def _add_finalized_native_run(db_path: Path, employee_id: int, *, pay_date: date) -> int:
    """Insert a finalized native run with one representative line; return its id."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    12,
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
                    origin="native",
                    gross=Decimal("1000.00"),
                    federal_tax=Decimal("100.00"),
                    provincial_tax=Decimal("50.00"),
                    cpp=Decimal("55.00"),
                    cpp2=Decimal("0.00"),
                    ei=Decimal("16.00"),
                    net=Decimal("779.00"),
                    employer_cpp=Decimal("55.00"),
                    employer_cpp2=Decimal("0.00"),
                    employer_ei=Decimal("22.40"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment="ON",
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return int(run_id)


@pytest.fixture
def seeded_run(initialized_db: Path, employee_id: int) -> int:
    """A finalized native run in the test tax year; return its id."""
    return _add_finalized_native_run(initialized_db, employee_id, pay_date=date(_TAX_YEAR, 1, 15))


# --------------------------------------------------------------------------- #
# Roster
# --------------------------------------------------------------------------- #
def test_roster_dialog_populates(initialized_db: Path, employee_id: int, qtbot: QtBot) -> None:
    view = RosterReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 1
    assert view._table is not None
    # Roster does not support IIF (journal/GL only).
    assert FORMAT_IIF not in view._table.formats


def test_roster_status_filter_regroups(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    view = RosterReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    terminated_index = view._status_combo.findData("terminated")
    view._status_combo.setCurrentIndex(terminated_index)
    # The seeded employee is active, so the terminated filter yields no rows.
    assert view._model.rowCount() == 0


# --------------------------------------------------------------------------- #
# Register
# --------------------------------------------------------------------------- #
def test_register_dialog_populates(initialized_db: Path, seeded_run: int, qtbot: QtBot) -> None:
    view = RegisterReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._run_combo.count() == 1
    assert view._run_combo.currentData() == seeded_run
    # One employee line plus the totals row.
    assert view._model.rowCount() == 2


def test_register_dialog_no_runs_is_empty(initialized_db: Path, qtbot: QtBot) -> None:
    view = RegisterReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._run_combo.count() == 0
    assert view._table is None
    assert view._model.rowCount() == 0


# --------------------------------------------------------------------------- #
# Journal
# --------------------------------------------------------------------------- #
def test_journal_dialog_populates_and_offers_iif(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    view = JournalReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None
    assert view._model.rowCount() > 0
    assert FORMAT_IIF in view._table.formats


# --------------------------------------------------------------------------- #
# General ledger
# --------------------------------------------------------------------------- #
def test_general_ledger_dialog_populates(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    view = GeneralLedgerReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None
    assert view._model.rowCount() > 0
    assert FORMAT_IIF in view._table.formats


# --------------------------------------------------------------------------- #
# Trial balance
# --------------------------------------------------------------------------- #
def test_trial_balance_dialog_populates(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    view = TrialBalanceReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None
    assert view._model.rowCount() > 0
    # Trial balance is a balance summary, not postings — the picker offers no IIF.
    assert FORMAT_IIF not in view._table.formats


# --------------------------------------------------------------------------- #
# Cost of labour
# --------------------------------------------------------------------------- #
def test_cost_of_labour_dialog_populates(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    view = CostOfLabourReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None
    # One employee row plus the total row.
    assert view._model.rowCount() == 2


def test_cost_of_labour_dialog_by_department_regroups(
    initialized_db: Path, employee_id: int, seeded_run: int, qtbot: QtBot
) -> None:
    """The new checkbox regroups the table by department."""
    # A second employee in a real department, with its own run. The seeded E001
    # (via ``seeded_run``) has no department → the "(no department)" bucket.
    other = create_employee(
        Employee(
            employee_number="E002",
            first_name="Cost",
            last_name="Centre",
            sin="046454286",
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("1000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            department="Engineering",
        ),
        db_path=initialized_db,
    )
    assert other.id is not None
    _add_finalized_native_run(initialized_db, other.id, pay_date=date(_TAX_YEAR, 2, 15))

    view = CostOfLabourReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    # Flat: two employee rows plus the grand-total row.
    assert view._model.rowCount() == 3

    view._by_department_box.setChecked(True)
    # Grouped: Engineering (header + row + subtotal) + (no department)
    # (header + row + subtotal) + the grand total = 7 rows.
    assert view._model.rowCount() == 7
    assert view._table is not None
    assert view._table.subtitle == "Grouped by department"


# --------------------------------------------------------------------------- #
# Remittance recap
# --------------------------------------------------------------------------- #
def test_remittance_recap_dialog_populates(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    view = RemittanceRecapReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None
    # One monthly period plus the total row.
    assert view._model.rowCount() >= 1


# --------------------------------------------------------------------------- #
# T4 reconciliation (no Year-End yet → read-only "run Year-End first")
# --------------------------------------------------------------------------- #
def test_t4_reconciliation_dialog_prompts_when_no_slips(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    # A seeded run exists but Year-End has not been run, so there are no stored
    # T4 slips. The reconciliation is strictly read-only: it returns an
    # empty report and the dialog surfaces a "run Year-End first" subtitle without
    # materialising slips or crashing.
    view = T4ReconciliationReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._table is not None  # an (empty) table is built, not an error
    assert view._model.rowCount() == 0
    assert "Year-End" in view._subtitle_label.text()


# --------------------------------------------------------------------------- #
# Employee detail
# --------------------------------------------------------------------------- #
def test_employee_detail_dialog_populates(
    initialized_db: Path, seeded_run: int, employee_id: int, qtbot: QtBot
) -> None:
    view = EmployeeDetailReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._employee_combo.count() == 1
    assert view._employee_combo.currentData() == employee_id
    assert view._table is not None
    # One pay line plus the YTD footer row.
    assert view._model.rowCount() == 2


def test_employee_detail_dialog_no_employees_is_empty(initialized_db: Path, qtbot: QtBot) -> None:
    view = EmployeeDetailReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._employee_combo.count() == 0
    assert view._table is None


# --------------------------------------------------------------------------- #
# Payroll summary
# --------------------------------------------------------------------------- #
def test_payroll_summary_dialog_populates(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    view = PayrollSummaryReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None
    assert view._model.rowCount() > 0


# --------------------------------------------------------------------------- #
# Format picker greying
# --------------------------------------------------------------------------- #
def test_format_picker_greys_iif_for_roster(
    initialized_db: Path, employee_id: int, qtbot: QtBot
) -> None:
    rows = employee_roster(db_path=initialized_db)
    table = roster_table(rows)
    picker = FormatPickerDialog(None, table)
    qtbot.addWidget(picker)
    # Standard formats enabled; IIF greyed out (not applicable to the roster).
    assert picker._buttons[FORMAT_PDF].isEnabled()
    assert picker._buttons[FORMAT_CSV].isEnabled()
    assert picker._buttons[FORMAT_XLSX].isEnabled()
    assert not picker._buttons[FORMAT_IIF].isEnabled()


def test_format_picker_enables_iif_for_journal(
    initialized_db: Path, seeded_run: int, qtbot: QtBot
) -> None:
    report = payroll_journal(tax_year=_TAX_YEAR, db_path=initialized_db)
    table = journal_table(report)
    picker = FormatPickerDialog(None, table)
    qtbot.addWidget(picker)
    assert picker._buttons[FORMAT_IIF].isEnabled()


# --------------------------------------------------------------------------- #
# Export through the worker path
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("fmt", [FORMAT_CSV, FORMAT_XLSX])
def test_export_writes_file(
    initialized_db: Path, seeded_run: int, qtbot: QtBot, tmp_path: Path, fmt: str
) -> None:
    view = JournalReportDialog(db_path=initialized_db)
    qtbot.addWidget(view)
    view._year_spin.setValue(_TAX_YEAR)
    assert view._table is not None

    out_path = tmp_path / f"journal.{fmt}"
    view._start_export_worker(view._table, fmt, out_path)
    qtbot.waitUntil(lambda: out_path.exists(), timeout=5000)
    qtbot.waitUntil(lambda: not view._active_workers, timeout=5000)

    assert out_path.exists()
    if fmt == FORMAT_CSV:
        content = out_path.read_text(encoding="utf-8-sig")
        assert "Debit" in content
    else:
        workbook = load_workbook(out_path)
        assert workbook.active is not None
