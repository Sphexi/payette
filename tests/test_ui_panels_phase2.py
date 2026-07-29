"""pytest-qt tests for the MDI workspace Phase 2 conversion.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Covers the parts that are new in Phase 2 — the former modal view/report dialogs
are now modeless :class:`~payette.ui.panels.base.WorkspacePanel`\\s hosted by the
:class:`~payette.ui.workspace.Workspace`:

* every registered panel has a stable identity and the registry/menu agree;
* the workspace can open (and *raise* rather than duplicate) each converted panel;
* the :mod:`payette.ui.event_bus` signal bus refreshes open panels live, and the
  converted panels emit the right signal when they mutate data;
* closing a panel tears down (cancels + detaches) any in-flight worker so a late
  result never reaches the destroyed widget (:func:`payette.ui.workers.cancel_workers`
  and :class:`~payette.ui.workspace.PanelSubWindow`).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import connect, execute
from payette.models import Employee
from payette.models.payrun import PayLine
from payette.services import create_employee, list_remittances
from payette.services.payruns import insert_pay_line
from payette.ui.event_bus import PayetteEventBus, get_event_bus
from payette.ui.panel_registry import (
    ALL_PANEL_CLASSES,
    DEFAULT_PANEL_CLASSES,
    WINDOWS_MENU_GROUPS,
)
from payette.ui.panels.base import WorkspacePanel
from payette.ui.workers import Worker, cancel_workers
from payette.ui.workspace import Workspace


@pytest.fixture
def _silence_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the blocking QMessageBox statics so a panel that reports an empty-data
    condition on construction never hangs the headless run."""
    for name in ("information", "warning", "question"):
        monkeypatch.setattr(
            QMessageBox, name, staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok)
        )


# --------------------------------------------------------------------------- #
# Registry / identity
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("panel_class", ALL_PANEL_CLASSES, ids=lambda c: c.PANEL_ID)
def test_registered_panels_have_stable_identity(panel_class: type[WorkspacePanel]) -> None:
    assert issubclass(panel_class, WorkspacePanel)
    assert panel_class.PANEL_ID
    assert panel_class.PANEL_TITLE


def test_registry_ids_unique_and_windows_menu_matches() -> None:
    ids = [cls.PANEL_ID for cls in ALL_PANEL_CLASSES]
    assert len(ids) == len(set(ids)), "panel ids must be unique"
    # The three at-a-glance dashboard panels stay the default (auto-open) set.
    assert {cls.PANEL_ID for cls in DEFAULT_PANEL_CLASSES} == {"dashboard", "roster", "payruns"}
    # Every Windows-menu entry resolves to a registered panel, and vice versa.
    menu_ids = {pid for _section, rows in WINDOWS_MENU_GROUPS for pid, _label in rows}
    assert menu_ids == set(ids)


# --------------------------------------------------------------------------- #
# Opening converted panels in the workspace
# --------------------------------------------------------------------------- #
def test_workspace_opens_every_registered_panel(
    initialized_db: Path, qtbot: QtBot, _silence_dialogs: None
) -> None:
    # Each registered panel (glance, view, and report) constructs and opens as a
    # sub-window against the migrated-but-empty database without raising.
    for cls in ALL_PANEL_CLASSES:
        workspace = Workspace(db_path=initialized_db)
        qtbot.addWidget(workspace)
        sub = workspace.open_panel(cls.PANEL_ID)
        assert sub is not None, cls.PANEL_ID
        assert isinstance(sub.widget(), cls)
        workspace.clear_panels()


def test_open_converted_panel_raises_existing(initialized_db: Path, qtbot: QtBot) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)

    first = workspace.open_panel("remittances")
    assert len(workspace.subWindowList()) == 1
    # Re-opening focuses the existing panel rather than duplicating it.
    again = workspace.open_panel("remittances")
    assert again is first
    assert len(workspace.subWindowList()) == 1

    workspace.open_panel("import_batches")
    assert len(workspace.subWindowList()) == 2
    assert set(workspace.open_panel_ids()) == {"remittances", "import_batches"}


# --------------------------------------------------------------------------- #
# Signal bus → live refresh
# --------------------------------------------------------------------------- #
def test_event_bus_signal_refreshes_open_panels(
    initialized_db: Path, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    sub = workspace.open_panel("roster")
    assert sub is not None
    panel = sub.widget()

    calls: list[int] = []
    monkeypatch.setattr(panel, "refresh", lambda: calls.append(1))

    # Any data-change signal fans out to every open panel's refresh.
    get_event_bus().employees_changed.emit()
    assert calls == [1]


def test_bus_connect_all_wires_every_signal(qtbot: QtBot) -> None:
    bus = PayetteEventBus()
    hits: list[int] = []
    bus.connect_all(lambda: hits.append(1))
    for name in PayetteEventBus.SIGNAL_NAMES:
        getattr(bus, name).emit()
    assert len(hits) == len(PayetteEventBus.SIGNAL_NAMES)


# --------------------------------------------------------------------------- #
# Worker teardown on close
# --------------------------------------------------------------------------- #
def test_cancel_workers_cancels_and_detaches() -> None:
    worker = Worker(lambda: None)
    delivered: list[object] = []
    worker.signals.finished.connect(delivered.append)

    cancel_workers([worker])

    assert worker.is_cancelled()
    # The slot was detached, so a result that still arrives is dropped.
    worker.signals.finished.emit("late-result")
    assert delivered == []


def test_closing_worker_panel_tears_down_in_flight_worker(
    initialized_db: Path, qtbot: QtBot
) -> None:
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    sub = workspace.open_panel("yearend_t4")
    assert sub is not None
    panel = sub.widget()

    delivered: list[object] = []
    worker = Worker(lambda: None)
    worker.signals.finished.connect(delivered.append)
    panel._active_workers.append(worker)  # type: ignore[attr-defined]

    # Closing the sub-window runs PanelSubWindow.closeEvent -> panel.teardown()
    # before the widget is destroyed, cancelling and detaching the worker.
    sub.close()
    qtbot.wait(10)

    assert worker.is_cancelled()
    worker.signals.finished.emit("late-result")
    assert delivered == []
    assert workspace.subWindowList() == []


# --------------------------------------------------------------------------- #
# Converted panels emit on mutation
# --------------------------------------------------------------------------- #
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


def test_remittance_panel_emits_signal_on_status_change(
    initialized_db: Path, qtbot: QtBot, _silence_dialogs: None
) -> None:
    from payette.ui.views import RemittanceView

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
    _add_finalized_native_run(initialized_db, employee.id, pay_date=date(2026, 1, 15))

    panel = RemittanceView(tax_year=2026, db_path=initialized_db)
    qtbot.addWidget(panel)
    panel.table.selectRow(0)

    # Marking the period remitted announces remittance_changed on the bus so other
    # open panels (e.g. the dashboard) refresh live.
    with qtbot.waitSignal(get_event_bus().remittance_changed, timeout=1000):
        panel.mark_remitted_button.click()

    assert list_remittances(2026, db_path=initialized_db)[0].status == "remitted"
