# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Dashboard panel — alerts + KPI tiles.

A read-only glance at the payroll's state, built entirely from
:func:`payette.services.dashboard.build_dashboard`: an alert strip (overdue
remittances, missing CRA data, upcoming deadlines) over a grid of KPI tiles (next
pay run, next remittance, year-end filing, YTD gross/deductions/employer cost, CRA
data freshness). No network, no writes, no PII — money is `Decimal`, formatted for
display only.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtWidgets import QGridLayout, QLabel, QVBoxLayout, QWidget

from payette.formatting import money
from payette.services.dashboard import (
    ALERT_ERROR,
    DashboardData,
    build_dashboard,
)
from payette.ui.panels.base import WorkspacePanel
from payette.ui.panels.tile import (
    EMPHASIS_ACCENT,
    EMPHASIS_ERROR,
    EMPHASIS_MUTED,
    EMPHASIS_NORMAL,
    StatTile,
)
from payette.ui.theme import mark_error_label, mark_hint_label

_TILE_COLUMNS = 3


class DashboardPanel(WorkspacePanel):
    """Read-only dashboard: alert strip + KPI tiles."""

    PANEL_ID = "dashboard"
    PANEL_TITLE = "Dashboard"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
        today: date | None = None,
    ) -> None:
        """Build the alert strip and tile grid, then load the initial data.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the read-only service calls.
            today: Reference date for due/overdue logic; defaults to today.
                Injectable so alert tests are deterministic.
        """
        super().__init__(parent, db_path=db_path)
        self._today = today

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(12)

        # Alert strip — a vertical stack rebuilt on every refresh.
        self._alerts_container = QWidget()
        self._alerts_layout = QVBoxLayout(self._alerts_container)
        self._alerts_layout.setContentsMargins(0, 0, 0, 0)
        self._alerts_layout.setSpacing(4)
        root.addWidget(self._alerts_container)

        # KPI tiles.
        self._next_run = StatTile("Next pay run")
        self._next_remittance = StatTile("Next remittance due")
        self._year_end = StatTile("T4 filing deadline")
        self._ytd_gross = StatTile("YTD gross")
        self._ytd_deductions = StatTile("YTD deductions")
        self._ytd_employer_cost = StatTile("YTD employer cost")
        self._cra_data = StatTile("CRA tax data")
        self._tiles = (
            self._next_run,
            self._next_remittance,
            self._year_end,
            self._ytd_gross,
            self._ytd_deductions,
            self._ytd_employer_cost,
            self._cra_data,
        )

        grid = QGridLayout()
        grid.setSpacing(10)
        for index, tile in enumerate(self._tiles):
            grid.addWidget(tile, index // _TILE_COLUMNS, index % _TILE_COLUMNS)
        for column in range(_TILE_COLUMNS):
            grid.setColumnStretch(column, 1)
        root.addLayout(grid)
        root.addStretch(1)

        self.refresh()

    def refresh(self) -> None:
        """Recompute the dashboard snapshot and repaint the alerts and tiles."""
        data = build_dashboard(today=self._today, db_path=self._db_path)
        self._rebuild_alerts(data)
        self._populate_tiles(data)
        for tile in self._tiles:
            tile.apply_theme()

    # -- Alerts -------------------------------------------------------------
    def _rebuild_alerts(self, data: DashboardData) -> None:
        """Replace the alert strip with the current snapshot's alerts."""
        while self._alerts_layout.count():
            item = self._alerts_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        for alert in data.alerts:
            label = QLabel(("⚠ " if alert.level == ALERT_ERROR else "• ") + alert.text)
            label.setWordWrap(True)
            if alert.level == ALERT_ERROR:
                mark_error_label(label)
            else:
                mark_hint_label(label)
            self._alerts_layout.addWidget(label)
        self._alerts_container.setVisible(bool(data.alerts))

    # -- Tiles --------------------------------------------------------------
    def _populate_tiles(self, data: DashboardData) -> None:
        """Fill each KPI tile from the snapshot (with graceful empty states)."""
        self._populate_next_run(data)
        self._populate_next_remittance(data)
        self._populate_year_end(data)

        self._ytd_gross.set_value(
            f"${money(data.ytd.gross)}",
            emphasis=EMPHASIS_ACCENT if data.ytd.has_activity else EMPHASIS_MUTED,
            sub=f"{data.tax_year} to date",
        )
        self._ytd_deductions.set_value(
            f"${money(data.ytd.deductions)}",
            emphasis=EMPHASIS_NORMAL if data.ytd.has_activity else EMPHASIS_MUTED,
            sub=f"{data.tax_year} to date",
        )
        self._ytd_employer_cost.set_value(
            f"${money(data.ytd.employer_cost)}",
            emphasis=EMPHASIS_NORMAL if data.ytd.has_activity else EMPHASIS_MUTED,
            sub="employer CPP/CPP2/EI + earnings",
        )
        self._populate_cra(data)

    def _populate_next_run(self, data: DashboardData) -> None:
        if not data.upcoming_runs:
            self._next_run.set_value("—", sub="No pay schedule set", emphasis=EMPHASIS_MUTED)
            return
        soonest = data.upcoming_runs[0]
        extra = f" (+{len(data.upcoming_runs) - 1} more)" if len(data.upcoming_runs) > 1 else ""
        sub = f"{soonest.period_start.isoformat()} to {soonest.period_end.isoformat()}{extra}"
        if soonest.overdue:
            sub = "Overdue · " + sub
        self._next_run.set_value(
            soonest.pay_date.isoformat(),
            sub=sub,
            emphasis=EMPHASIS_ERROR if soonest.overdue else EMPHASIS_ACCENT,
        )

    def _populate_next_remittance(self, data: DashboardData) -> None:
        if data.overdue_remittances:
            oldest = data.overdue_remittances[0]
            self._next_remittance.set_value(
                oldest.due_date.isoformat(),
                sub=f"OVERDUE · {oldest.period_label} · ${money(oldest.amount)}",
                emphasis=EMPHASIS_ERROR,
            )
            return
        nxt = data.next_remittance
        if nxt is None:
            sub = (
                "No remitter frequency set"
                if not data.remitter_configured
                else "Nothing outstanding"
            )
            self._next_remittance.set_value("—", sub=sub, emphasis=EMPHASIS_MUTED)
            return
        self._next_remittance.set_value(
            nxt.due_date.isoformat(),
            sub=f"{nxt.period_label} · ${money(nxt.amount)}",
            emphasis=EMPHASIS_NORMAL,
        )

    def _populate_year_end(self, data: DashboardData) -> None:
        year_end = data.year_end
        sub = f"T4s for {year_end.tax_year}"
        if not year_end.has_activity:
            sub += " · no activity yet"
        soon = 0 <= year_end.days_until <= 60 and year_end.has_activity
        self._year_end.set_value(
            year_end.deadline.isoformat(),
            sub=sub,
            emphasis=EMPHASIS_ERROR if soon else EMPHASIS_MUTED,
        )

    def _populate_cra(self, data: DashboardData) -> None:
        cra = data.cra
        if not cra.has_data:
            self._cra_data.set_value("None", sub="No edition downloaded", emphasis=EMPHASIS_ERROR)
            return
        if not cra.in_effect:
            self._cra_data.set_value(
                cra.latest_label or "—",
                sub="No edition in effect for today",
                emphasis=EMPHASIS_ERROR,
            )
            return
        downloaded = (
            cra.active_downloaded_at.date().isoformat()
            if cra.active_downloaded_at is not None
            else "date unknown"
        )
        # Signature badge: a repo fetch / signed import is "verified"; a
        # locally-built (CSV download) or unsigned config is "unofficial".
        trust = " · verified" if cra.active_signature_status == "verified" else " · unofficial"
        sub = f"downloaded {downloaded}{trust}"
        if cra.pending_effective_start is not None:
            sub += f"\nNext edition installed, effective {cra.pending_effective_start.isoformat()}"
        self._cra_data.set_value(
            cra.active_label or "—",
            sub=sub,
            emphasis=EMPHASIS_NORMAL,
        )
