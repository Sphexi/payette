"""pytest-qt tests for the Record of Employment view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives :class:`~payette.ui.views.roe_view.RoeView` through its real widgets — the
employee selector (which prefills the computed fields), the reason combo, and the
worker-backed generate actions (with the service render functions patched to
lightweight stubs and the blocking dialogs patched out).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import create_employee, save_employer
from payette.services.payruns import insert_pay_line
from payette.ui.views import RoeView
from payette.ui.views import roe_view as rv


@pytest.fixture
def seeded_db(initialized_db: Path) -> Path:
    """A database with an employer and a terminated employee with biweekly history."""
    save_employer(
        Employer(
            legal_name="Acme Widgets Ltd",
            business_number="123456789",
            rp_account="RP0001",
            contact_name="Pat Manager",
            contact_phone="416-555-0000",
        ),
        db_path=initialized_db,
    )
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jane",
            last_name="Doe",
            sin="046454286",
            date_of_birth=date(1985, 6, 15),
            province_of_employment="ON",
            pay_period=26,
            pay_rate=Decimal("2000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            hire_date=date(2024, 1, 8),
            termination_date=date(2026, 6, 26),
            status="terminated",
        ),
        db_path=initialized_db,
    )
    assert employee.id is not None
    runs = [
        (date(2026, 6, 12), date(2026, 5, 30), date(2026, 6, 12), Decimal("80")),
        (date(2026, 6, 26), date(2026, 6, 13), date(2026, 6, 26), Decimal("70")),
    ]
    with connect(initialized_db) as conn:
        conn.execute("BEGIN")
        for pay_date, start, end, hours in runs:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, 26, 'imported', 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    start.isoformat(),
                    end.isoformat(),
                    datetime.now(UTC).isoformat(),
                ),
            )
            insert_pay_line(
                conn,
                PayLine(
                    pay_run_id=cursor.lastrowid,
                    employee_id=employee.id,
                    origin="imported",
                    gross=Decimal("2000.00"),
                    federal_tax=Decimal("0"),
                    provincial_tax=Decimal("0"),
                    cpp=Decimal("0"),
                    cpp2=Decimal("0"),
                    ei=Decimal("0"),
                    net=Decimal("2000.00"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment="ON",
                    insurable_hours=hours,
                ),
            )
        conn.execute("COMMIT")
    return initialized_db


def test_view_prefills_from_history(seeded_db: Path, qtbot: QtBot) -> None:
    view = RoeView(db_path=seeded_db)
    qtbot.addWidget(view)

    assert view.employee_combo.count() == 1
    assert view.period_label.text() == "Biweekly"
    assert view.hours_edit.text() == "150.00"  # 80 + 70
    assert "4,000.00" in view.earnings_label.text()  # 2 * 2000
    assert view.sheet_button.isEnabled()


def test_generate_xml_dispatches(
    seeded_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_xml(roe: object, out_path: object) -> Path:
        calls.append(str(out_path))
        Path(str(out_path)).write_bytes(b"<ROEHEADER/>")
        return Path(str(out_path))

    out = tmp_path / "roe.xml"
    monkeypatch.setattr(rv, "generate_roe_xml", fake_xml)
    monkeypatch.setattr(
        rv.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(out), "XML files (*.xml)")),
    )
    monkeypatch.setattr(
        rv.QMessageBox,
        "question",
        staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
    )

    view = RoeView(db_path=seeded_db)
    qtbot.addWidget(view)
    view.xml_button.click()

    qtbot.waitUntil(lambda: len(calls) == 1, timeout=3000)
    assert calls[0] == str(out)


def test_reason_k_without_comment_warns(
    seeded_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting reason K with no comment is rejected before any file is written."""
    warnings: list[str] = []
    monkeypatch.setattr(
        rv.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(str(a[2])) or QMessageBox.StandardButton.Ok),
    )
    # QFileDialog must never be reached; make it fail loudly if it is.
    monkeypatch.setattr(
        rv.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: pytest.fail("save dialog should not open on invalid ROE")),
    )

    view = RoeView(db_path=seeded_db)
    qtbot.addWidget(view)
    index = view.reason_combo.findData("K")
    view.reason_combo.setCurrentIndex(index)
    view.sheet_button.click()

    assert warnings
    assert "block 18" in warnings[0].lower()


def test_generate_error_shows_warning(
    seeded_db: Path, qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []

    def boom(roe: object, out_path: object) -> Path:
        raise RuntimeError("disk full")

    monkeypatch.setattr(rv, "generate_roe_sheet", boom)
    monkeypatch.setattr(
        rv.QFileDialog,
        "getSaveFileName",
        staticmethod(lambda *a, **k: (str(tmp_path / "roe.pdf"), "PDF files (*.pdf)")),
    )
    monkeypatch.setattr(
        rv.QMessageBox,
        "warning",
        staticmethod(lambda *a, **k: warnings.append(str(a[2])) or QMessageBox.StandardButton.Ok),
    )

    view = RoeView(db_path=seeded_db)
    qtbot.addWidget(view)
    view.sheet_button.click()

    qtbot.waitUntil(lambda: len(warnings) == 1, timeout=3000)
    assert "disk full" in warnings[0]
