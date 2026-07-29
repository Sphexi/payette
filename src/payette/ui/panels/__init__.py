# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Modeless workspace panels for the MDI home workspace.

Each panel is a read-only, synchronous :class:`~payette.ui.panels.base.WorkspacePanel`
the :class:`~payette.ui.workspace.Workspace` hosts inside a movable/resizable
``QMdiSubWindow``.
"""

from __future__ import annotations

from payette.ui.panels.base import WorkspacePanel
from payette.ui.panels.dashboard_panel import DashboardPanel
from payette.ui.panels.payruns_panel import PayRunsPanel
from payette.ui.panels.roster_panel import EmployeeRosterPanel

# Panels shown by default on unlock (and offered in the Windows menu), in order.
DEFAULT_PANELS: tuple[type[WorkspacePanel], ...] = (
    DashboardPanel,
    EmployeeRosterPanel,
    PayRunsPanel,
)

__all__ = [
    "DEFAULT_PANELS",
    "DashboardPanel",
    "EmployeeRosterPanel",
    "PayRunsPanel",
    "WorkspacePanel",
]
