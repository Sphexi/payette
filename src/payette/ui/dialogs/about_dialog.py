# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The *About Payette* dialog.

Shows the application name and short description, the resolved **version** (from
the installed package metadata — a single source of truth, never a hand-copied
literal), the **source-repository** URL, quick links to the authoritative **CRA**
and **Revenu Québec** payroll resources, and the licence/attribution note.

The dialog performs **no network call** on open. External links are opened in the
operator's system browser via :func:`QDesktopServices.openUrl` only when the
operator clicks them — the only outbound action, and it moves no data.
"""

from __future__ import annotations

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from payette import __version__
from payette.ui import about_links

#: Short one-line description shown under the app name.
_DESCRIPTION = "Canadian payroll for one employer, run locally on your own machine."

#: Licence / attribution note. The project is proprietary (see pyproject.toml);
#: the calculation engine is vendored under its own licence, and CRA/RQ data is
#: Crown copyright fetched by the operator — surfaced here for transparency.
_ATTRIBUTION = (
    "Proprietary — © Sphexi. All rights reserved.\n"
    "Payroll figures follow the CRA T4127 formulas. CRA and Revenu Québec rate "
    "data is Crown copyright, downloaded by the operator; it is not bundled with "
    "the application."
)


class AboutDialog(QDialog):
    """A modal *About* dialog with version, repository, and tax-site links."""

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the About dialog.

        Args:
            parent: The parent widget (typically the main window).
        """
        super().__init__(parent)
        self.setWindowTitle("About Payette")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)

        title = QLabel("Payette", self)
        title_font = title.font()
        title_font.setPointSize(title_font.pointSize() + 6)
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title)

        layout.addWidget(QLabel(_DESCRIPTION, self))

        self._version_label = QLabel(f"Version {__version__}", self)
        layout.addWidget(self._version_label)

        # Source repository — an external link that opens in the system browser.
        repo_label = QLabel(
            f'Source: <a href="{about_links.REPO_URL}">{about_links.REPO_URL}</a>',
            self,
        )
        repo_label.setOpenExternalLinks(False)
        repo_label.linkActivated.connect(self._open_external)
        layout.addWidget(repo_label)

        layout.addWidget(self._separator())

        # Authoritative tax-site link groups (CRA, Revenu Québec).
        for group in about_links.LINK_GROUPS:
            heading = QLabel(group.title, self)
            heading_font = heading.font()
            heading_font.setBold(True)
            heading.setFont(heading_font)
            layout.addWidget(heading)
            for label, url in group.links:
                link = QLabel(f'<a href="{url}">{label}</a>', self)
                link.setOpenExternalLinks(False)
                link.linkActivated.connect(self._open_external)
                link.setWordWrap(True)
                layout.addWidget(link)

        layout.addWidget(self._separator())

        attribution = QLabel(_ATTRIBUTION, self)
        attribution.setWordWrap(True)
        layout.addWidget(attribution)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def _separator(self) -> QFrame:
        """Return a horizontal separator line."""
        line = QFrame(self)
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        return line

    def _open_external(self, url: str) -> None:
        """Open an external link in the operator's system browser.

        Args:
            url: The ``https://`` URL activated by the operator.
        """
        QDesktopServices.openUrl(QUrl(url))
