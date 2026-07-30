"""pytest-qt tests for the Pay Runs panel lifecycle actions.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
The panel's context menu is exercised through its handler methods (``_edit_run`` /
``_delete_run`` / ``_reopen_run`` and the row → run mapping) rather than by driving
a native ``QMenu``, which cannot be clicked headless. The pay-run *dialog* the edit
path launches is replaced with a lightweight fake so the tests assert *which* run
it was opened on without opening a real modal.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

import pytest
from PySide6.QtWidgets import QMessageBox
from pytestqt.qtbot import QtBot

import payette.ui.dialogs as dialogs_module
from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee
from payette.services import (
    create_employee,
    create_native_draft,
    finalize_run,
    get_run,
)
from payette.services import payruns as payruns_module
from payette.ui.panels import payruns_panel as panel_module
from payette.ui.panels.payruns_panel import PayRunsPanel


def _employee(**overrides: object) -> Employee:
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": "046454286",
        "date_of_birth": date(1990, 3, 4),
        "province_of_employment": "ON",
        "pay_period": 26,
        "pay_rate": Decimal("2500.00"),
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


def _stub_calculate(
    req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
) -> DeductionResponse:
    return DeductionResponse(
        federal_tax=Decimal("100.00"),
        provincial_tax=Decimal("50.00"),
        total_tax=Decimal("150.00"),
        cpp_total=Decimal("55.00"),
        cpp_base_portion=Decimal("55.00"),
        cpp2=Decimal("0.00"),
        ei_premium=Decimal("16.00"),
        total_deductions=Decimal("221.00"),
        bonus_tax=None,
        annual_taxable_income=Decimal("0"),
        basic_federal_tax=Decimal("0"),
        annual_federal_tax=Decimal("0"),
        basic_provincial_tax=Decimal("0"),
        annual_provincial_tax=Decimal("0"),
    )


class _FakeDialog:
    """Records the run it was opened on; never shows a real modal."""

    opened: ClassVar[list[int | None]] = []

    def __init__(
        self, parent: object = None, *, db_path: object = None, pay_run_id: int | None = None
    ) -> None:
        _FakeDialog.opened.append(pay_run_id)

    def exec(self) -> int:
        return 0


@pytest.fixture(autouse=True)
def _fake_dialog(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeDialog.opened = []
    # The panel does ``from payette.ui.dialogs import PayRunDialog`` lazily, so
    # patching the attribute on that module intercepts the construction.
    monkeypatch.setattr(dialogs_module, "PayRunDialog", _FakeDialog)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)
    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _draft(db_path: Path, *, pay_date: date, employee_id: int | None = None) -> int:
    if employee_id is None:
        employee_id = create_employee(_employee(), db_path=db_path).id
    result = create_native_draft(
        pay_date=pay_date,
        period_start=pay_date,
        period_end=pay_date,
        pay_period=26,
        db_path=db_path,
    )
    assert result.run.id is not None
    return result.run.id


def _finalized(db_path: Path, *, pay_date: date, employee_id: int | None = None) -> int:
    run_id = _draft(db_path, pay_date=pay_date, employee_id=employee_id)
    finalize_run(run_id, db_path=db_path)
    return run_id


def test_rows_map_to_runs(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    run_id = _draft(initialized_db, pay_date=date(2026, 1, 15))
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)
    assert [r.id for r in panel._runs] == [run_id]
    assert panel._run_at(0).id == run_id
    assert panel._run_at(5) is None


def test_delete_draft_confirmed_removes_it(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    run_id = _draft(initialized_db, pay_date=date(2026, 1, 15))
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel_module.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
        )
        panel._delete_run(panel._run_at(0))

    assert get_run(run_id, db_path=initialized_db) is None
    assert panel._runs == []


def test_delete_draft_declined_keeps_it(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    run_id = _draft(initialized_db, pay_date=date(2026, 1, 15))
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel_module.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.No),
        )
        panel._delete_run(panel._run_at(0))

    assert get_run(run_id, db_path=initialized_db) is not None
    assert [r.id for r in panel._runs] == [run_id]


def test_edit_draft_opens_dialog_on_that_run(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    run_id = _draft(initialized_db, pay_date=date(2026, 1, 15))
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    panel._edit_run(panel._run_at(0))
    assert _FakeDialog.opened == [run_id]


def test_double_click_finalized_row_does_nothing(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    _finalized(initialized_db, pay_date=date(2026, 1, 15))
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    panel._on_double_click(panel._model.index(0, 0))
    assert _FakeDialog.opened == []  # no edit dialog for a finalized row


def test_reopen_blocked_warns_and_leaves_finalized(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    emp = create_employee(_employee(), db_path=initialized_db).id
    january = _finalized(initialized_db, pay_date=date(2026, 1, 15), employee_id=emp)
    _finalized(initialized_db, pay_date=date(2026, 2, 15), employee_id=emp)  # later → blocks
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)
    january_run = next(r for r in panel._runs if r.id == january)

    warnings: list[str] = []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel_module.QMessageBox,
            "warning",
            staticmethod(lambda _p, _t, text, *a, **k: warnings.append(text)),
        )
        mp.setattr(
            panel_module.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
        )
        panel._reopen_run(january_run)

    assert warnings and "cannot be reopened" in warnings[0]
    assert get_run(january, db_path=initialized_db).status == "finalized"
    assert _FakeDialog.opened == []


def test_reopen_confirmed_unlocks_and_opens_dialog(
    qtbot: QtBot, initialized_db: Path, edition: Edition, engine: None
) -> None:
    run_id = _finalized(initialized_db, pay_date=date(2026, 6, 15))
    panel = PayRunsPanel(db_path=initialized_db)
    qtbot.addWidget(panel)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel_module.QMessageBox,
            "question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
        )
        panel._reopen_run(panel._run_at(0))

    assert get_run(run_id, db_path=initialized_db).status == "draft"
    assert _FakeDialog.opened == [run_id]
