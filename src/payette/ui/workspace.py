# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The MDI home workspace.

:class:`Workspace` is the ``QMdiArea`` that becomes the main window's central
widget. It hosts the read-only :mod:`payette.ui.panels` as movable/resizable
modeless sub-windows, and owns three responsibilities beyond stock ``QMdiArea``:

* **a panel registry** — open a panel by id (focusing it if already open);
* **lock hygiene** — :meth:`clear_panels` removes every sub-window on lock so no
  vault data is visible while the database is locked;
* **layout persistence** — :meth:`save_layout` / :meth:`restore_layout` remember
  which panels were open and each one's geometry across close/unlock (a
  "favourite layout"), stored in the app-level ``QSettings`` (panel ids +
  geometry only — non-sensitive, never in the vault).

All panel content is read-only and synchronous; the workspace itself performs no
database access (it only constructs panels, which read on their own refresh).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QMdiArea, QMdiSubWindow, QWidget

from payette.logging import get_logger
from payette.ui.event_bus import get_event_bus
from payette.ui.icons import panel_icon
from payette.ui.panel_registry import ALL_PANEL_CLASSES, DEFAULT_PANEL_CLASSES
from payette.ui.panels import WorkspacePanel

_logger = get_logger("payette.ui.workspace")

# QSettings group holding the remembered layout (app-level, not the vault).
_LAYOUT_GROUP = "workspace"
_OPEN_KEY = "open"
_GEOMETRY_KEY = "geometry"


class PanelSubWindow(QMdiSubWindow):
    """A workspace sub-window that tears its panel down on close.

    ``QMdiSubWindow`` deletes its inner widget as a child (the sub-window carries
    ``WA_DeleteOnClose``), which fires the widget's destructor but not a close
    event, so a panel that started a worker would never get a chance to detach it.
    This subclass calls the panel's :meth:`~payette.ui.panels.base.WorkspacePanel.teardown`
    on close — before the widget is destroyed — so worker-bearing panels cancel and
    detach their in-flight tasks and no late result reaches a dead widget.
    """

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override name
        """Run the hosted panel's teardown, then close normally."""
        widget = self.widget()
        if isinstance(widget, WorkspacePanel):
            widget.teardown()
        super().closeEvent(event)


class Workspace(QMdiArea):
    """The central MDI area hosting the read-only workspace panels."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Build an empty workspace.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target passed to each panel it constructs.
                Defaults to the configured (unlocked) database; tests inject an
                isolated path.
        """
        super().__init__(parent)
        self._db_path = db_path
        self._panel_classes: dict[str, type[WorkspacePanel]] = {
            cls.PANEL_ID: cls for cls in ALL_PANEL_CLASSES
        }
        self.setViewMode(QMdiArea.ViewMode.SubWindowView)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # Any data-change signal refreshes every open panel, so a
        # mutation in one modeless panel updates the others live. Qt drops this
        # connection automatically when the workspace is destroyed.
        get_event_bus().connect_all(self.refresh_all)

    # -- Panel registry -----------------------------------------------------
    def _find_subwindow(self, panel_id: str) -> QMdiSubWindow | None:
        """Return the open sub-window hosting ``panel_id``, or ``None``."""
        for sub in self.subWindowList():
            widget = sub.widget()
            if isinstance(widget, WorkspacePanel) and panel_id == widget.PANEL_ID:
                return sub
        return None

    def open_panel(self, panel_id: str) -> QMdiSubWindow | None:
        """Open ``panel_id`` (or focus it if already open).

        Args:
            panel_id: The :attr:`~payette.ui.panels.base.WorkspacePanel.PANEL_ID`
                to open.

        Returns:
            The hosting sub-window, or ``None`` if ``panel_id`` is unknown.
        """
        existing = self._find_subwindow(panel_id)
        if existing is not None:
            existing.showNormal()
            self.setActiveSubWindow(existing)
            return existing

        panel_class = self._panel_classes.get(panel_id)
        if panel_class is None:
            _logger.warning("workspace_unknown_panel", panel_id=panel_id)
            return None

        panel = panel_class(db_path=self._db_path)
        # A PanelSubWindow forwards its close to the panel's teardown() so a
        # worker-bearing panel detaches in-flight tasks before it is destroyed.
        sub = PanelSubWindow()
        sub.setWidget(panel)
        self.addSubWindow(sub)
        sub.setWindowTitle(panel.title())
        # Per-panel title-bar icon — replaces the generic Qt logo in
        # the caption corner and, when maximized, in the menu-bar corner. Tinted to
        # the current theme; re-tinted on a theme switch via :meth:`refresh_all`.
        sub.setWindowIcon(panel_icon(panel.PANEL_ID))
        sub.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        sub.show()
        _logger.info("workspace_panel_opened", panel_id=panel_id)
        return sub

    def open_panel_ids(self) -> list[str]:
        """Return the ids of the currently open panels (in sub-window order)."""
        ids: list[str] = []
        for sub in self.subWindowList():
            widget = sub.widget()
            if isinstance(widget, WorkspacePanel):
                ids.append(widget.PANEL_ID)
        return ids

    def refresh_all(self) -> None:
        """Refresh every open panel (read-only recompute) and re-tint its icon.

        Also re-applies each sub-window's title-bar icon from the current theme so
        a theme switch (which routes through here after the Settings dialog closes)
        leaves the caption glyphs legible. Re-tinting is cheap: the icon loader
        caches by ``(glyph, color)``, so an unchanged theme is a cache hit.
        """
        for sub in self.subWindowList():
            widget = sub.widget()
            if isinstance(widget, WorkspacePanel):
                sub.setWindowIcon(panel_icon(widget.PANEL_ID))
                widget.refresh()

    def clear_panels(self) -> None:
        """Close every sub-window (called on lock so no data is left visible)."""
        self.closeAllSubWindows()

    def populate_default(self) -> None:
        """Open the default (glance) panel set and tile them."""
        for cls in DEFAULT_PANEL_CLASSES:
            self.open_panel(cls.PANEL_ID)
        self.tileSubWindows()

    # -- Layout persistence -------------------------------------------------
    @staticmethod
    def _settings() -> QSettings:
        """Return the app-level QSettings scope holding the layout."""
        return QSettings("Payette", "Payette")

    def save_layout(self) -> None:
        """Persist the open panels and their geometry as the favourite layout.

        Stores only panel ids and per-panel window geometry — non-sensitive, so it
        lives in the app-level ``QSettings`` (works while locked) and never in the
        vault. Safe to call while panels are open; performs no database access.
        """
        settings = self._settings()
        settings.beginGroup(_LAYOUT_GROUP)
        settings.remove("")  # clear any stale geometry keys for closed panels
        ids = self.open_panel_ids()
        settings.setValue(_OPEN_KEY, ids)
        for sub in self.subWindowList():
            widget = sub.widget()
            if isinstance(widget, WorkspacePanel):
                settings.setValue(f"{_GEOMETRY_KEY}/{widget.PANEL_ID}", sub.saveGeometry())
        settings.endGroup()
        settings.sync()
        _logger.info("workspace_layout_saved", panels=len(ids))

    def has_saved_layout(self) -> bool:
        """Return whether a non-empty layout has been remembered."""
        return bool(self._saved_panel_ids())

    def _saved_panel_ids(self) -> list[str]:
        """Return the remembered open-panel ids (tolerating QSettings' scalars)."""
        raw = self._settings().value(f"{_LAYOUT_GROUP}/{_OPEN_KEY}", [])
        if raw is None:
            return []
        if isinstance(raw, (list, tuple)):
            return [str(item) for item in raw]
        return [str(raw)]  # QSettings collapses a single-element list to a scalar

    def restore_layout(self) -> bool:
        """Reopen the remembered panels and restore their geometry.

        Returns:
            ``True`` if a saved layout was applied, ``False`` if none was stored
            (the caller then falls back to :meth:`populate_default`).
        """
        ids = self._saved_panel_ids()
        if not ids:
            return False
        settings = self._settings()
        for panel_id in ids:
            sub = self.open_panel(panel_id)
            if sub is None:
                continue
            geometry = settings.value(f"{_LAYOUT_GROUP}/{_GEOMETRY_KEY}/{panel_id}")
            if geometry is not None:
                sub.restoreGeometry(geometry)
        self._ensure_visible()
        _logger.info("workspace_layout_restored", panels=len(ids))
        return True

    def _ensure_visible(self) -> None:
        """Guarantee the restored panels are actually on screen.

        A layout saved when the workspace had a different size (or with a
        minimized/off-screen sub-window) can restore panels outside the current
        viewport, leaving the workspace looking empty on unlock. If no open panel
        is both un-minimized and overlaps the viewport, un-minimize them all and
        fall back to tiling so the operator always lands on visible windows.
        """
        subs = self.subWindowList()
        if not subs:
            return
        viewport = self.viewport().rect()
        if any(not sub.isMinimized() and sub.geometry().intersects(viewport) for sub in subs):
            return
        for sub in subs:
            sub.showNormal()
        self.tileSubWindows()
