# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The base class every workspace panel derives from.

A :class:`WorkspacePanel` is a plain ``QWidget`` the workspace wraps in a
``QMdiSubWindow``. Panels are **read-only, synchronous, and offline**: their
:meth:`refresh` pulls stored figures from the services and repaints, with no
writes, no network, and no worker threads.

Each concrete panel declares a stable :attr:`PANEL_ID` (used as the layout-
persistence key and the Windows-menu identity) and a human :attr:`PANEL_TITLE`
(the sub-window caption). Panels accept an optional ``db_path`` so tests can point
them at an isolated database, mirroring the existing view dialogs.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QWidget


class WorkspacePanel(QWidget):
    """Abstract base for a read-only MDI workspace panel.

    Subclasses set :attr:`PANEL_ID` / :attr:`PANEL_TITLE` and implement
    :meth:`refresh` (a synchronous, read-only repaint from the services). The
    constructor stores ``db_path`` for the subclass's service calls; production
    passes ``None`` (the configured, unlocked database) and tests pass an isolated
    path.
    """

    #: Stable identifier — the layout-persistence key and Windows-menu identity.
    PANEL_ID: str = ""
    #: Human-readable sub-window caption.
    PANEL_TITLE: str = ""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Store the database target; subclasses build their widgets.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the panel's read-only service
                calls. Defaults to the configured (unlocked) database.
        """
        super().__init__(parent)
        self._db_path = db_path

    def title(self) -> str:
        """Return the sub-window caption (defaults to :attr:`PANEL_TITLE`)."""
        return self.PANEL_TITLE

    def refresh(self) -> None:
        """Recompute the panel's read-only content from the services.

        Called when the panel is created, on unlock, after a mutating modal dialog
        closes, and when any data-change signal fires on the
        :mod:`~payette.ui.event_bus`. Subclasses must override.
        """
        raise NotImplementedError

    def teardown(self) -> None:
        """Release resources just before the panel's sub-window closes.

        The default is a no-op. Panels that start :class:`~payette.ui.workers.Worker`
        tasks (Year-End, T4A, ROE, the reports) override this to cancel and detach
        any in-flight worker so a late result cannot reach the widget after it is
        destroyed. Called from
        :meth:`~payette.ui.workspace.PanelSubWindow.closeEvent`.
        """
