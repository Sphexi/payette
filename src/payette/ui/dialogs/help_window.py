# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The topic-based *Help Contents* window.

A modeless-friendly :class:`QDialog` with a topics pane (:class:`QListWidget`) and
a content pane (:class:`QTextBrowser`) that renders the **bundled, offline** help
pages vendored under ``src/payette/assets/help``. There is **no web engine and no
remote resource**: pages are local HTML loaded through :class:`QTextBrowser`
(Qt rich text). Selecting a topic loads its page; internal links navigate between
the local pages; external (``http``/``https``) links defer to the operator's
system browser via :func:`QDesktopServices.openUrl`.
"""

from __future__ import annotations

from typing import NamedTuple

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from payette.paths import help_assets_dir

#: Qt item-data role used to stash each topic's page filename on its list item.
_FILENAME_ROLE = Qt.ItemDataRole.UserRole


class HelpTopic(NamedTuple):
    """A single help topic: its display title and its bundled page filename."""

    title: str
    filename: str


#: The help topics, in display order. Filenames match the vendored pages under
#: ``src/payette/assets/help`` (bundled into the exe via ``payette.spec`` datas).
TOPICS: tuple[HelpTopic, ...] = (
    HelpTopic("Welcome", "index.html"),
    HelpTopic("Getting started & the vault", "getting-started.html"),
    HelpTopic("Employer & employees", "employer-employees.html"),
    HelpTopic("App settings & payment defaults", "settings.html"),
    HelpTopic("Running a pay run & YTD", "pay-run.html"),
    HelpTopic("Importing historical entries", "imports.html"),
    HelpTopic("Paystubs, cheques & EFT files", "paystubs-payments.html"),
    HelpTopic("Remittances", "remittances.html"),
    HelpTopic("Year-end: T4 slips, Summary & XML", "year-end.html"),
    HelpTopic("Records of Employment (ROE)", "roe.html"),
    HelpTopic("Where your data lives & backups", "data-backup.html"),
    HelpTopic("Troubleshooting & CRA data", "troubleshooting.html"),
)


class HelpWindow(QDialog):
    """A topic-based viewer for the bundled, offline help pages."""

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the Help window and load the first topic.

        Args:
            parent: The parent widget (typically the main window).
        """
        super().__init__(parent)
        self.setWindowTitle("Payette Help")
        self.resize(820, 560)

        self._help_dir = help_assets_dir()

        layout = QVBoxLayout(self)
        body = QHBoxLayout()
        layout.addLayout(body)

        self._topics = QListWidget(self)
        self._topics.setMaximumWidth(240)
        for topic in TOPICS:
            item = QListWidgetItem(topic.title, self._topics)
            item.setData(_FILENAME_ROLE, topic.filename)
        self._topics.currentRowChanged.connect(self._on_topic_changed)
        body.addWidget(self._topics)

        self._browser = QTextBrowser(self)
        # Resolve relative links (between help pages) against the help directory.
        self._browser.setSearchPaths([str(self._help_dir)])
        # We handle link clicks ourselves so external links open in the system
        # browser rather than being loaded into the (offline) text browser.
        self._browser.setOpenLinks(False)
        self._browser.setOpenExternalLinks(False)
        self._browser.anchorClicked.connect(self._on_anchor_clicked)
        body.addWidget(self._browser, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

        if self._topics.count() > 0:
            self._topics.setCurrentRow(0)

    def _on_topic_changed(self, row: int) -> None:
        """Load the page for the selected topic row.

        Args:
            row: The newly selected row index (``-1`` when the list is cleared).
        """
        if row < 0:
            return
        item = self._topics.item(row)
        if item is None:
            return
        filename = str(item.data(_FILENAME_ROLE))
        self._load_page(filename)

    def _load_page(self, filename: str) -> None:
        """Render a bundled help page by filename.

        Args:
            filename: The page filename relative to the help directory.
        """
        page = self._help_dir / filename
        if not page.is_file():
            self._browser.setHtml(
                f"<h1>Help page not found</h1><p>Could not locate <code>{filename}</code>.</p>"
            )
            return
        self._browser.setSource(QUrl.fromLocalFile(str(page)))

    def _on_anchor_clicked(self, url: QUrl) -> None:
        """Route a clicked link: external → system browser, internal → local page.

        Args:
            url: The URL of the activated anchor.
        """
        scheme = url.scheme().lower()
        if scheme in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
            return
        # A relative/local link between help pages — navigate the browser and keep
        # the topics list selection in sync when the target is a known topic.
        self._browser.setSource(url)
        target = url.fileName()
        for row in range(self._topics.count()):
            item = self._topics.item(row)
            if item is not None and str(item.data(_FILENAME_ROLE)) == target:
                self._topics.blockSignals(True)
                self._topics.setCurrentRow(row)
                self._topics.blockSignals(False)
                break
