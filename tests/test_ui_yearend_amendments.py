"""pytest-qt tests for the amend/cancel workflow on the year-end view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Seeds an employer, two employees with finalized lines, and their stored slips,
then drives :class:`~payette.ui.views.yearend_view.YearEndView`'s amend/cancel
dialog and amendment-XML action. The amendment path reads stored slips (no CRA
data needed).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.engine.interface import AnnualMaximums
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import (
    create_employee,
    list_t4_slips,
    refresh_t4_slips,
    save_employer,
)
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
def amend_db(initialized_db: Path) -> Path:
    """DB with an employer, two employees, finalized lines, and stored slips."""
    save_employer(
        Employer(
            legal_name="Acme Widgets Ltd",
            operating_name="Acme Widgets",
            business_number="123456789",
            rp_account="123456789RP0001",
            contact_name="Jane Manager",
            contact_email="payroll@acme.example",
            contact_phone="(613) 555-1234",
        ),
        db_path=initialized_db,
    )
    ids = []
    for number, sin, last in (("E001", "046454286", "Alpha"), ("E002", "193456787", "Beta")):
        employee = create_employee(
            Employee(
                employee_number=number,
                first_name="Jane",
                last_name=last,
                sin=sin,
                date_of_birth=date(1985, 6, 15),
                province_of_employment="ON",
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
        ids.append(employee.id)
    with connect(initialized_db) as conn:
        conn.execute("BEGIN")
        cursor = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
            "VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
            (
                f"{TAX_YEAR}-06-30",
                f"{TAX_YEAR}-06-01",
                f"{TAX_YEAR}-06-30",
                12,
                datetime.now(UTC).isoformat(),
            ),
        )
        run_id = cursor.lastrowid
        assert run_id is not None
        for employee_id in ids:
            insert_pay_line(
                conn,
                PayLine(
                    pay_run_id=run_id,
                    employee_id=employee_id,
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


def test_amend_dialog_marks_slip(
    amend_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = YearEndView(tax_year=TAX_YEAR, db_path=amend_db)
    qtbot.addWidget(view)

    captured: dict[str, yev._AmendmentDialog] = {}

    def fake_exec(self: yev._AmendmentDialog) -> int:
        # Mark the first slip amended with a note, then accept.
        _employee_id, _province, _sequence, combo, note_field = self._rows[0]
        combo.setCurrentIndex(combo.findData("A"))
        note_field.setText("Corrected income tax")
        captured["dialog"] = self
        return int(yev.QDialog.DialogCode.Accepted)

    monkeypatch.setattr(yev._AmendmentDialog, "exec", fake_exec)
    view.amend_button.click()

    # The mark persisted and the table reloaded showing 'A'.
    slips = {s.employee_id: s for s in list_t4_slips(TAX_YEAR, db_path=amend_db)}
    marked = captured["dialog"]._rows[0][0]
    assert slips[marked].report_type_code == "A"
    assert slips[marked].amendment_note == "Corrected income tax"
    # The report-type column shows the amended marker.
    report_col = yev._HEADERS.index("Report type")
    texts = [view._model.item(r, report_col).text() for r in range(view._model.rowCount())]
    assert any("amended" in t for t in texts)


def test_amend_dialog_result_values(amend_db: Path, qtbot: QtBot) -> None:
    slips = list_t4_slips(TAX_YEAR, db_path=amend_db)
    rows = [
        (s.employee_id, s.province_of_employment, s.sequence, f"E{i}", s.report_type_code, "")
        for i, s in enumerate(slips)
    ]
    dialog = yev._AmendmentDialog(rows=rows, tax_year=TAX_YEAR)
    qtbot.addWidget(dialog)
    combo = dialog._rows[0][3]
    combo.setCurrentIndex(combo.findData("C"))
    dialog._rows[0][4].setText("Void slip")

    values = dialog.result_values()
    assert values[0][3] == "C"
    assert values[0][4] == "Void slip"
    assert values[1][3] == "O"


def test_amendment_xml_action_generates_file(
    amend_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    slip = list_t4_slips(TAX_YEAR, db_path=amend_db)[0]
    from payette.services import set_report_type

    set_report_type(
        TAX_YEAR,
        slip.employee_id,
        slip.province_of_employment,
        "A",
        amendment_note="Fixed",
        db_path=amend_db,
    )
    out = tmp_path / "t4_amendment.xml"
    monkeypatch.setattr(yev.YearEndView, "_ask_save_path", lambda self, *a, **k: str(out))
    # Skip the "open the file?" prompt.
    monkeypatch.setattr(yev.YearEndView, "_offer_open", lambda self, *a, **k: None)

    view = YearEndView(tax_year=TAX_YEAR, db_path=amend_db)
    qtbot.addWidget(view)
    view.amendment_xml_button.click()

    qtbot.waitUntil(out.exists, timeout=5000)
    xml = out.read_bytes()
    assert b"<rpt_tcd>A</rpt_tcd>" in xml
    assert b"<fileramendmentnote>Fixed</fileramendmentnote>" in xml


def test_amendment_xml_action_reports_no_marks(
    amend_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With no A/C slip the worker errors and the operator is warned (no file)."""
    out = tmp_path / "none.xml"
    monkeypatch.setattr(yev.YearEndView, "_ask_save_path", lambda self, *a, **k: str(out))
    warnings: list[str] = []
    monkeypatch.setattr(
        yev.QMessageBox, "warning", lambda *a, **k: warnings.append(a[2] if len(a) > 2 else "")
    )

    view = YearEndView(tax_year=TAX_YEAR, db_path=amend_db)
    qtbot.addWidget(view)
    view.amendment_xml_button.click()

    qtbot.waitUntil(lambda: bool(warnings), timeout=5000)
    assert not out.exists()
    assert any("amend" in w.lower() for w in warnings)
