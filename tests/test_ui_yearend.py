"""pytest-qt tests for the year-end T4 view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.views.yearend_view.YearEndView` through its real
widgets — the year selector, the slip table, and the generate actions. The slip
table loads persisted slips (seeded via the service with explicit maximums so no
CRA data is required); the worker-backed generate actions are exercised with the
service functions patched to lightweight stubs and blocking dialogs patched out.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.engine.interface import AnnualMaximums
from payette.models.employee import Employee
from payette.models.payrun import PayLine
from payette.services import create_employee, refresh_t4_slips
from payette.services.payruns import insert_pay_line
from payette.ui.views import YearEndView
from payette.ui.views import yearend_view as yev

TAX_YEAR = 2025

_MAX = AnnualMaximums(
    ympe=Decimal("74600.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("85000.00"),
    ei_max_insurable=Decimal("65700.00"),
    qpip_max_insurable=Decimal("98000.00"),
)


@pytest.fixture
def seeded_db(initialized_db: Path) -> Path:
    """A database with one finalized native run and computed T4 slips."""
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jane",
            last_name="Doe",
            sin="046454286",
            date_of_birth=date(1985, 6, 15),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("5000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
        ),
        db_path=initialized_db,
    )
    assert employee.id is not None
    with connect(initialized_db) as conn:
        conn.execute("BEGIN")
        cursor = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
            "VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
            (
                f"{TAX_YEAR}-01-31",
                f"{TAX_YEAR}-01-01",
                f"{TAX_YEAR}-01-31",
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
                employee_id=employee.id,
                origin="native",
                gross=Decimal("5000.00"),
                federal_tax=Decimal("700.00"),
                provincial_tax=Decimal("300.00"),
                cpp=Decimal("300.00"),
                cpp2=Decimal("0"),
                ei=Decimal("80.00"),
                net=Decimal("3620.00"),
                employer_cpp=Decimal("300.00"),
                employer_ei=Decimal("112.00"),
                td1_federal_claim_code=1,
                td1_provincial_claim_code=1,
                province_of_employment="ON",
            ),
        )
        conn.execute("COMMIT")
    refresh_t4_slips(TAX_YEAR, maximums=_MAX, db_path=initialized_db)
    return initialized_db


def test_table_loads_stored_slips(seeded_db: Path, qtbot: QtBot) -> None:
    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 1
    assert view._model.item(0, 0).text().startswith("Doe, Jane")
    assert view._model.item(0, 1).text() == "ON"  # province
    # Reference columns by header so the assertions survive column additions (a
    # later change inserted a "Report type" column).
    box14_col = yev._HEADERS.index("Box 14 (income)")
    box22_col = yev._HEADERS.index("Box 22 (tax)")
    report_col = yev._HEADERS.index("Report type")
    assert view._model.item(0, box14_col).text() == "5,000.00"  # box 14
    assert view._model.item(0, box22_col).text() == "1,000.00"  # box 22 (700+300)
    assert view._model.item(0, report_col).text() == "O — original"  # default


def test_qc_slip_shows_qpp_qpip_columns(initialized_db: Path, qtbot: QtBot) -> None:
    """A QC slip surfaces QPP/QPIP (boxes 17/17A/55/56) in the year-end view."""
    employee = create_employee(
        Employee(
            employee_number="E900",
            first_name="Marie",
            last_name="Tremblay",
            sin="046454286",
            date_of_birth=date(1985, 6, 15),
            province_of_employment="QC",
            pay_period=12,
            pay_rate=Decimal("5000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
        ),
        db_path=initialized_db,
    )
    assert employee.id is not None
    with connect(initialized_db) as conn:
        conn.execute("BEGIN")
        cursor = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
            "VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
            (
                f"{TAX_YEAR}-01-31",
                f"{TAX_YEAR}-01-01",
                f"{TAX_YEAR}-01-31",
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
                employee_id=employee.id,
                origin="native",
                gross=Decimal("5000.00"),
                federal_tax=Decimal("700.00"),
                provincial_tax=Decimal("300.00"),
                cpp=Decimal("300.00"),  # QPP for a QC line
                cpp2=Decimal("15.00"),  # QPP2
                ei=Decimal("80.00"),
                qpip=Decimal("22.00"),  # box 55
                net=Decimal("3583.00"),
                td1_federal_claim_code=1,
                td1_provincial_claim_code=1,
                province_of_employment="QC",
            ),
        )
        conn.execute("COMMIT")
    refresh_t4_slips(TAX_YEAR, maximums=_MAX, db_path=initialized_db)

    view = YearEndView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    assert view._model.rowCount() == 1
    assert view._model.item(0, 1).text() == "QC"
    qpp_col = yev._HEADERS.index("Box 17 (QPP)")
    qpp2_col = yev._HEADERS.index("Box 17A (QPP2)")
    qpip_col = yev._HEADERS.index("Box 55 (QPIP)")
    qpip_ins_col = yev._HEADERS.index("Box 56 (QPIP insurable)")
    cpp_col = yev._HEADERS.index("Box 16 (CPP)")
    assert view._model.item(0, qpp_col).text() == "300.00"
    assert view._model.item(0, qpp2_col).text() == "15.00"
    assert view._model.item(0, qpip_col).text() == "22.00"
    assert view._model.item(0, qpip_ins_col).text() == "5,000.00"
    # CPP box is blank (0) on a QC slip — CPP/QPP are mutually exclusive.
    assert view._model.item(0, cpp_col).text() == "0.00"


def test_year_switch_reloads(seeded_db: Path, qtbot: QtBot) -> None:
    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    view.year_spin.setValue(TAX_YEAR + 1)  # no slips for the next year
    assert view._model.rowCount() == 0


def test_edit_and_save_pension_adjustment(seeded_db: Path, qtbot: QtBot) -> None:
    """Editing the box-52 cell and clicking Save persists the PA."""
    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    view._model.item(0, yev._PA_COLUMN).setText("2400.00")

    view._on_save_pension_adjustments()

    # Reloaded from the DB, the PA cell now shows the saved figure.
    assert view._model.item(0, yev._PA_COLUMN).text() == "2,400.00"


def test_edit_and_save_psw_income_code_96(seeded_db: Path, qtbot: QtBot) -> None:
    """Editing the code-96 cell and clicking Save persists the amount."""
    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    view._model.item(0, yev._PSW_COLUMN).setText("100.00")

    view._on_save_pension_adjustments()

    assert view._model.item(0, yev._PSW_COLUMN).text() == "100.00"


def test_code_96_above_box_14_is_refused_before_any_row_is_saved(
    seeded_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code-96 amount above box 14 is reported by row and nothing is written."""
    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    warnings: list[str] = []
    monkeypatch.setattr(
        yev.QMessageBox,
        "warning",
        staticmethod(lambda _p, _t, text, *a, **k: warnings.append(text)),
    )
    view._model.item(0, yev._PA_COLUMN).setText("2400.00")
    view._model.item(0, yev._PSW_COLUMN).setText("999999999.00")

    view._on_save_pension_adjustments()
    view.reload()

    assert "Row 1" in warnings[0]
    assert view._model.item(0, yev._PA_COLUMN).text() != "2,400.00"


def test_save_fisher_amounts_persists(
    seeded_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting a slip and entering fisher amounts persists them."""
    from decimal import Decimal

    from payette.services import list_t4_slips

    # Make the seeded employee a self-employed fisher so the entry is valid.
    with connect(seeded_db) as conn:
        conn.execute("UPDATE employee SET employment_code = 17")

    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    view.reload()
    view.table.selectRow(0)

    # Drive the modal fisher dialog: accept it and return gross + type 2.
    monkeypatch.setattr(
        yev._FisherAmountsDialog, "exec", lambda self: yev.QDialog.DialogCode.Accepted
    )
    monkeypatch.setattr(
        yev._FisherAmountsDialog,
        "result_values",
        lambda self: (Decimal("48000.00"), 2),
    )

    view._on_edit_fisher_amounts()

    slip = list_t4_slips(TAX_YEAR, db_path=seeded_db)[0]
    assert slip.fisher_gross_income == Decimal("48000.00")
    assert slip.fisher_type == 2


def test_generate_xml_dispatches(
    seeded_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[int, str]] = []

    def fake_xml(tax_year: int, out_path: object, **kw: object) -> Path:
        calls.append((tax_year, str(out_path)))
        Path(str(out_path)).write_bytes(b"<?xml version='1.0'?><Submission/>")
        return Path(str(out_path))

    out = tmp_path / "t4.xml"
    monkeypatch.setattr(yev, "generate_t4_xml", fake_xml)
    monkeypatch.setattr(
        yev.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out), "XML files (*.xml)")),
    )
    monkeypatch.setattr(
        yev.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )

    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    view.xml_button.click()

    qtbot.waitUntil(lambda: len(calls) == 1, timeout=3000)
    assert calls[0][0] == TAX_YEAR


def test_generate_error_shows_warning(
    seeded_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []

    def boom(*a: object, **k: object) -> Path:
        raise RuntimeError("edition not downloaded")

    monkeypatch.setattr(yev, "generate_t4_slips_pdf", boom)
    monkeypatch.setattr(
        yev.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(tmp_path / "s.pdf"), "PDF files (*.pdf)")),
    )
    monkeypatch.setattr(
        yev.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(str(a[2])) or QMessageBox.StandardButton.Ok),
    )

    view = YearEndView(tax_year=TAX_YEAR, db_path=seeded_db)
    qtbot.addWidget(view)
    view.slips_pdf_button.click()

    qtbot.waitUntil(lambda: len(warnings) == 1, timeout=3000)
    assert "edition not downloaded" in warnings[0]
