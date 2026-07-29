"""pytest-qt tests for taxable-benefit Other Information on the year-end view.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Seeds a finalized native line with a ``pay_benefit`` row, then drives
:class:`~payette.ui.views.yearend_view.YearEndView`'s "Other Information" action
and asserts the assembled slip's Other Information code/amount is surfaced. The
assembly is run with an explicit ``maximums`` override so the test needs no CRA
data on disk (matching ``tests/test_ui_yearend.py``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from payette.db import connect, execute, fetch_all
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
def benefit_db(initialized_db: Path) -> Path:
    """A DB with an employer, employee, finalized line, and one automobile benefit."""
    save_employer(Employer(legal_name="Acme Widgets Ltd."), db_path=initialized_db)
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
        line_rows = fetch_all(conn, "SELECT id FROM pay_line WHERE pay_run_id = ?", (run_id,))
        line_id = int(line_rows[0]["id"])
        execute(
            conn,
            "INSERT INTO pay_benefit "
            "(pay_line_id, benefit_type, amount, oi_code, in_box14, pensionable, insurable) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (line_id, "automobile", "500.00", 34, 1, 1, 0),
        )
        conn.execute("COMMIT")
    refresh_t4_slips(TAX_YEAR, maximums=_MAX, db_path=initialized_db)
    return initialized_db


def _with_maximums(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route the view's assembly through the explicit test maximums (no CRA data)."""
    real = yev.assemble_t4_documents
    monkeypatch.setattr(
        yev, "assemble_t4_documents", lambda tax_year, **kw: real(tax_year, maximums=_MAX, **kw)
    )


def test_other_information_action_surfaces_benefit_code(
    benefit_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_maximums(monkeypatch)
    view = YearEndView(tax_year=TAX_YEAR, db_path=benefit_db)
    qtbot.addWidget(view)

    view.other_info_button.click()

    qtbot.waitUntil(lambda: "Personal use" in view.other_info_label.text(), timeout=3000)
    text = view.other_info_label.text()
    assert "code 34" in text
    assert "500.00" in text
    assert "Doe, Jane" in text or "Jane Doe" in text
    # With the two shipped benefit types no overflow arises.
    assert "continuation slip" not in text


def test_populate_other_information_flags_overflow(qtbot: QtBot, initialized_db: Path) -> None:
    """A slip with >6 codes is flagged as producing a continuation (overflow) slip."""
    from payette.output.t4 import T4SlipData
    from payette.output.t4_xml import MAX_OTHER_INFORMATION_PER_SLIP, OtherInfo

    view = YearEndView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    # Build more than the 6-per-slip schema cap of Other Information pairs so the
    # panel flags the continuation (overflow) slip. Codes are all mapped in t4.xsd.
    oi = [OtherInfo(code=c, amount=Decimal("10.00")) for c in (30, 31, 32, 34, 40)]
    oi += [OtherInfo(code=30, amount=Decimal("5.00")), OtherInfo(code=31, amount=Decimal("5.00"))]
    assert len(oi) > MAX_OTHER_INFORMATION_PER_SLIP
    slip = T4SlipData(
        tax_year=TAX_YEAR,
        employer_name="Acme",
        employee_name="Doe, Jane",
        employee_first_name="Jane",
        employee_last_name="Doe",
        employee_sin="046454286",
        province_of_employment="ON",
        other_information=oi,
    )

    view._populate_other_information([slip])

    assert "continuation slip" in view.other_info_label.text()


def test_year_switch_resets_other_information_panel(
    benefit_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_maximums(monkeypatch)
    view = YearEndView(tax_year=TAX_YEAR, db_path=benefit_db)
    qtbot.addWidget(view)
    view.other_info_button.click()
    qtbot.waitUntil(lambda: "Personal use" in view.other_info_label.text(), timeout=3000)

    view.year_spin.setValue(TAX_YEAR + 1)

    assert "Personal use" not in view.other_info_label.text()
