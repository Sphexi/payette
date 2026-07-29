"""pytest-qt tests for the MDI workspace and its panels (Phase 1).

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Drives the read-only :mod:`payette.ui.panels` and the
:class:`~payette.ui.workspace.Workspace` against the isolated migrated test
database: panels render seeded data and empty states, the dashboard's alert strip
fires on overdue conditions, the workspace opens/focuses/clears panels, and the
favourite layout round-trips through ``QSettings``.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.models import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.services import create_employee, save_employer
from payette.services.payruns import insert_pay_line
from payette.ui.panels import DashboardPanel, EmployeeRosterPanel, PayRunsPanel
from payette.ui.workspace import Workspace

_TODAY = date(2026, 7, 22)


def _seed_employee(
    db_path: Path,
    *,
    number: str = "E001",
    first: str = "Jane",
    last: str = "Doe",
    sin: str = "046454286",
    status: str = "active",
) -> int:
    employee = create_employee(
        Employee(
            employee_number=number,
            first_name=first,
            last_name=last,
            sin=sin,
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("1000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            status=status,
            termination_date=date(2026, 5, 31) if status == "terminated" else None,
        ),
        db_path=db_path,
    )
    assert employee.id is not None
    return employee.id


def _add_finalized_native_run(db_path: Path, employee_id: int, *, pay_date: date) -> None:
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


# --------------------------------------------------------------------------- #
# Dashboard panel
# --------------------------------------------------------------------------- #
def test_dashboard_panel_renders_totals(initialized_db: Path, qtbot: QtBot) -> None:
    employee_id = _seed_employee(initialized_db)
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 13))

    panel = DashboardPanel(db_path=initialized_db, today=_TODAY)
    qtbot.addWidget(panel)

    assert panel._ytd_gross.value_text() == "$1,000.00"
    assert panel._ytd_deductions.value_text() == "$221.00"
    assert panel._ytd_employer_cost.value_text() == "$1,077.40"


def test_dashboard_panel_empty_state(initialized_db: Path, qtbot: QtBot) -> None:
    panel = DashboardPanel(db_path=initialized_db, today=_TODAY)
    qtbot.addWidget(panel)

    assert panel._next_run.value_text() == "—"
    assert panel._ytd_gross.value_text() == "$0.00"
    assert panel._cra_data.value_text() == "None"
    # No CRA data → the alert strip is shown (not hidden) with at least one alert.
    # isVisible() needs a shown top-level; a headless unshown panel uses isHidden().
    assert not panel._alerts_container.isHidden()
    assert panel._alerts_layout.count() >= 1


def test_dashboard_panel_overdue_alert(initialized_db: Path, qtbot: QtBot) -> None:
    save_employer(Employer(legal_name="Acme Co", remitter_type="monthly"), db_path=initialized_db)
    employee_id = _seed_employee(initialized_db)
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 1, 15))

    panel = DashboardPanel(db_path=initialized_db, today=_TODAY)
    qtbot.addWidget(panel)

    texts = [
        panel._alerts_layout.itemAt(i).widget().text()  # type: ignore[union-attr]
        for i in range(panel._alerts_layout.count())
    ]
    assert any("overdue" in text for text in texts)
    # The next-remittance tile surfaces the overdue period's due date (not "—").
    assert panel._next_remittance.value_text() != "—"


# --------------------------------------------------------------------------- #
# Roster panel
# --------------------------------------------------------------------------- #
def test_roster_panel_counts_and_no_pii(initialized_db: Path, qtbot: QtBot) -> None:
    _seed_employee(initialized_db, number="E001", sin="046454286")
    _seed_employee(
        initialized_db, number="E002", first="Sam", last="Roy", sin="193456787", status="terminated"
    )

    panel = EmployeeRosterPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    assert panel._headcount.value_text() == "2"
    assert panel._active.value_text() == "1"
    assert panel._terminated.value_text() == "1"
    assert panel._model.rowCount() == 2

    # No PII (SIN) leaks into any cell of the roster.
    cells = [
        panel._model.item(row, col).text()
        for row in range(panel._model.rowCount())
        for col in range(panel._model.columnCount())
    ]
    assert not any("046454286" in c or "193456787" in c for c in cells)


def test_roster_panel_empty_state(initialized_db: Path, qtbot: QtBot) -> None:
    panel = EmployeeRosterPanel(db_path=initialized_db)
    qtbot.addWidget(panel)
    assert panel._headcount.value_text() == "0"
    assert panel._model.rowCount() == 0


# --------------------------------------------------------------------------- #
# Pay runs panel
# --------------------------------------------------------------------------- #
def test_payruns_panel_counts_and_net(initialized_db: Path, qtbot: QtBot) -> None:
    employee_id = _seed_employee(initialized_db)
    _add_finalized_native_run(initialized_db, employee_id, pay_date=date(2026, 3, 13))

    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    assert panel._total.value_text() == "1"
    assert panel._finalized.value_text() == "1"
    assert panel._model.rowCount() == 1
    # Net-total column (last) shows the summed net of the run's lines.
    net_cell = panel._model.item(0, panel._model.columnCount() - 1).text()
    assert net_cell == "779.00"


# --------------------------------------------------------------------------- #
# Workspace
# --------------------------------------------------------------------------- #
def test_workspace_open_focus_and_clear(initialized_db: Path, qtbot: QtBot) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)

    workspace.open_panel("dashboard")
    assert len(workspace.subWindowList()) == 1
    # Re-opening focuses the existing panel rather than duplicating it.
    workspace.open_panel("dashboard")
    assert len(workspace.subWindowList()) == 1

    workspace.open_panel("roster")
    assert len(workspace.subWindowList()) == 2
    assert set(workspace.open_panel_ids()) == {"dashboard", "roster"}

    workspace.refresh_all()  # read-only; must not raise

    workspace.clear_panels()
    qtbot.wait(10)
    assert workspace.subWindowList() == []


def test_open_panel_sets_panel_icon(initialized_db: Path, qtbot: QtBot) -> None:
    # Each sub-window gets its panel-specific title-bar icon (not the
    # generic Qt logo), matching the shared icon loader.
    from payette.ui.icons import panel_icon

    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    sub = workspace.open_panel("dashboard")
    assert sub is not None
    assert not sub.windowIcon().isNull()
    assert (
        sub.windowIcon().pixmap(16, 16).toImage()
        == panel_icon("dashboard").pixmap(16, 16).toImage()
    )


def test_workspace_unknown_panel_is_ignored(initialized_db: Path, qtbot: QtBot) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    assert workspace.open_panel("does-not-exist") is None
    assert workspace.subWindowList() == []


def test_workspace_layout_round_trip(initialized_db: Path, qtbot: QtBot) -> None:
    first = Workspace(db_path=initialized_db)
    qtbot.addWidget(first)
    first.open_panel("dashboard")
    first.open_panel("payruns")
    first.save_layout()

    second = Workspace(db_path=initialized_db)
    qtbot.addWidget(second)
    assert second.has_saved_layout() is True
    assert second.restore_layout() is True
    assert set(second.open_panel_ids()) == {"dashboard", "payruns"}


def test_workspace_no_saved_layout_returns_false(initialized_db: Path, qtbot: QtBot) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    assert workspace.has_saved_layout() is False
    assert workspace.restore_layout() is False


def test_workspace_populate_default_opens_all(initialized_db: Path, qtbot: QtBot) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    workspace.populate_default()
    assert set(workspace.open_panel_ids()) == {"dashboard", "roster", "payruns"}


def test_restore_off_screen_layout_is_made_visible(initialized_db: Path, qtbot: QtBot) -> None:
    # A layout saved with an off-screen sub-window (e.g. from a different area
    # size) must not leave the workspace looking empty on restore — the guard
    # re-tiles it back into view.
    first = Workspace(db_path=initialized_db)
    qtbot.addWidget(first)
    first.resize(800, 600)
    sub = first.open_panel("dashboard")
    assert sub is not None
    sub.setGeometry(4000, 4000, 300, 200)  # far off-screen
    first.save_layout()

    second = Workspace(db_path=initialized_db)
    qtbot.addWidget(second)
    second.resize(800, 600)
    assert second.restore_layout() is True
    restored = second.subWindowList()
    assert restored
    # The panel was pulled back from its off-screen position by the guard.
    assert restored[0].geometry().x() < 4000


@pytest.mark.parametrize("panel_class", [DashboardPanel, EmployeeRosterPanel, PayRunsPanel])
def test_panels_have_stable_identity(panel_class: type) -> None:
    assert panel_class.PANEL_ID
    assert panel_class.PANEL_TITLE
