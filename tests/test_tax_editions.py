"""Tax editions overview service, panel, and dashboard line."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from payette.engine.editions import Edition, register_edition
from payette.services import build_dashboard, build_tax_edition_overview
from payette.ui.event_bus import get_event_bus
from payette.ui.panels.dashboard_panel import DashboardPanel
from payette.ui.views import TaxEditionsView
from payette.ui.workspace import Workspace

_JAN_2026 = date(2026, 1, 1)
_JUL_2026 = date(2026, 7, 1)
_JAN_2027 = date(2027, 1, 1)
_DECEMBER = date(2026, 12, 17)


def _edition(idx: int, start: date) -> Edition:
    return Edition(
        id=idx,
        label=f"{start.year}-{start.month:02d}",
        effective_start=start,
        downloaded_at=None,
    )


def _overview(starts: list[date], today: date):
    editions = [_edition(i, s) for i, s in enumerate(starts, 1)]
    return build_tax_edition_overview(
        editions, today, status_for=lambda _label: "Tax configuration"
    )


@pytest.mark.parametrize(
    ("starts", "today", "gaps", "pending"),
    [
        ([_JAN_2026, _JUL_2026], date(2026, 8, 1), [2027], None),
        ([_JAN_2026, _JUL_2026], _DECEMBER, [2027], None),
        ([_JAN_2026, _JAN_2027], _DECEMBER, [], "2027-01"),
        ([_JAN_2026], date(2027, 1, 5), [2027, 2028], None),
        ([], date(2026, 3, 1), [2026, 2027], None),
    ],
)
def test_overview_reports_gaps_and_pending_edition(
    starts: list[date], today: date, gaps: list[int], pending: str | None
) -> None:
    overview = _overview(starts, today)

    assert [g.tax_year for g in overview.groups if g.gap_message] == gaps
    assert (overview.pending.label if overview.pending else None) == pending


def test_overview_groups_editions_by_year_and_words_the_gap() -> None:
    overview = _overview([_JUL_2026, _JAN_2026], _DECEMBER)

    by_year = {g.tax_year: g for g in overview.groups}
    assert [r.label for r in by_year[2026].editions] == ["2026-01", "2026-07"]
    assert by_year[2027].gap_message == (
        "2027: not installed — required for pay dates from 2027-01-01"
    )


def test_panel_lists_years_and_gap_and_refreshes_on_bus(initialized_db: Path, qtbot: QtBot) -> None:
    register_edition("2026-01", _JAN_2026, db_path=initialized_db)
    workspace = Workspace(db_path=initialized_db)
    qtbot.addWidget(workspace)
    sub = workspace.open_panel("tax_editions")
    assert sub is not None
    panel = sub.widget()
    assert isinstance(panel, TaxEditionsView)
    panel._today = _DECEMBER
    panel.refresh()

    assert panel._model.rowCount() == 2
    assert panel._model.item(0, 1).text() == "2026-01"
    assert panel._model.item(0, 3).text() == "CSVs only (no tax configuration)"
    assert panel._model.item(1, 3).text() == "Not installed"
    assert "2027: not installed" in panel.gap_label.text()

    register_edition("2027-01", _JAN_2027, db_path=initialized_db)
    get_event_bus().tax_data_changed.emit()

    assert panel._model.rowCount() == 2
    assert panel._model.item(1, 1).text() == "2027-01"
    assert panel.gap_label.text() == ""


def test_dashboard_cra_tile_shows_pending_edition(initialized_db: Path, qtbot: QtBot) -> None:
    register_edition("2026-07", _JUL_2026, db_path=initialized_db)
    register_edition("2027-01", _JAN_2027, db_path=initialized_db)

    data = build_dashboard(today=_DECEMBER, db_path=initialized_db)
    panel = DashboardPanel(db_path=initialized_db)
    qtbot.addWidget(panel)
    panel._populate_cra(data)

    assert data.cra.pending_effective_start == _JAN_2027
    assert "Next edition installed, effective 2027-01-01" in panel._cra_data._sub_label.text()
