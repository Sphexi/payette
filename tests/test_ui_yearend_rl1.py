"""pytest-qt tests for the RL-1 year-end action.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives the RL-1 (Quebec) XML button on
:class:`~payette.ui.views.yearend_view.YearEndView`: the worker-backed action is
exercised with :func:`payette.output.rl1.generate_rl1_xml` patched to a
lightweight stub and the blocking file/confirm dialogs patched out.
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
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import create_employee, refresh_t4_slips, save_employer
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
def qc_seeded_db(initialized_db: Path) -> Path:
    """A database with one finalized QC run, an employer, and computed slips."""
    save_employer(
        Employer(legal_name="Fromagerie Inc", rp_account="123456789RP0001"),
        db_path=initialized_db,
    )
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
            dental_benefit_code=2,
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
                provincial_tax=Decimal("400.00"),
                cpp=Decimal("300.00"),
                cpp2=Decimal("15.00"),
                ei=Decimal("80.00"),
                qpip=Decimal("22.00"),
                employer_qpip=Decimal("31.00"),
                net=Decimal("3483.00"),
                td1_federal_claim_code=1,
                td1_provincial_claim_code=1,
                province_of_employment="QC",
            ),
        )
        conn.execute("COMMIT")
    refresh_t4_slips(TAX_YEAR, maximums=_MAX, db_path=initialized_db)
    return initialized_db


def test_generate_rl1_xml_dispatches(
    qc_seeded_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clicking the RL-1 button dispatches generate_rl1_xml on a worker thread."""
    calls: list[tuple[int, str]] = []

    def fake_rl1(tax_year: int, out_path: object, **kw: object) -> Path:
        calls.append((tax_year, str(out_path)))
        Path(str(out_path)).write_bytes(b"<?xml version='1.0'?><RL1Submission/>")
        return Path(str(out_path))

    out = tmp_path / "rl1.xml"
    monkeypatch.setattr(yev, "generate_rl1_xml", fake_rl1)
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

    view = YearEndView(tax_year=TAX_YEAR, db_path=qc_seeded_db)
    qtbot.addWidget(view)
    view.rl1_xml_button.click()

    qtbot.waitUntil(lambda: len(calls) == 1, timeout=3000)
    assert calls[0][0] == TAX_YEAR


def test_generate_rl1_no_quebec_shows_warning(
    qc_seeded_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A no-Quebec-slips failure surfaces as a warning to the operator."""
    warnings: list[str] = []

    def boom(*a: object, **k: object) -> Path:
        raise RuntimeError("No Quebec slips for 2025")

    monkeypatch.setattr(yev, "generate_rl1_xml", boom)
    monkeypatch.setattr(
        yev.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(tmp_path / "rl1.xml"), "XML files (*.xml)")),
    )
    monkeypatch.setattr(
        yev.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(str(a[2])) or QMessageBox.StandardButton.Ok),
    )

    view = YearEndView(tax_year=TAX_YEAR, db_path=qc_seeded_db)
    qtbot.addWidget(view)
    view.rl1_xml_button.click()

    qtbot.waitUntil(lambda: len(warnings) == 1, timeout=3000)
    assert "Quebec" in warnings[0]
