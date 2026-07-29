"""pytest-qt tests for the in-app Help & Guidance features.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).

Covers:
* the *Help* menu actions open the About and Help windows, and stay enabled while
  the vault is locked;
* the About dialog surfaces the resolved version string and the expected link set
  (repo + CRA + Revenu Québec);
* the Help window lists every topic and renders a selected page's content;
* external links open in the system browser (not the offline text browser);
* opening the About/Help windows performs **no network access**;
* a sample of key input fields across the forms carry non-empty tooltips.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

import payette
from payette.ui import about_links, help_text
from payette.ui.dialogs import (
    AboutDialog,
    EmployeeDialog,
    EmployerDialog,
    HelpWindow,
    SettingsDialog,
)
from payette.ui.dialogs.help_window import TOPICS
from payette.ui.main_window import MainWindow


@pytest.fixture
def window(qtbot: QtBot) -> MainWindow:
    """A constructed, qtbot-managed MainWindow, not yet shown."""
    win = MainWindow()
    qtbot.addWidget(win)
    return win


@pytest.fixture
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if any outbound socket connection is attempted.

    A strong, deterministic "no network" guard: the About dialog and Help window
    render only bundled local resources, so constructing them must never open an
    outbound connection.
    """

    def _blocked(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected outbound network connection")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)


class TestHelpMenu:
    """The Help menu wires the About and Help actions and stays lock-independent."""

    def test_help_actions_exist(self, window: MainWindow) -> None:
        assert window._about_action is not None
        assert window._help_contents_action is not None

    def test_help_actions_enabled_while_locked(self, window: MainWindow) -> None:
        # The window launches locked; Help/About touch no data and must remain
        # available (they are deliberately excluded from ``_data_actions``).
        assert not window._session.is_unlocked()
        assert window._about_action.isEnabled()
        assert window._help_contents_action.isEnabled()
        assert window._about_action not in window._data_actions
        assert window._help_contents_action not in window._data_actions

    def test_about_handler_opens_dialog(
        self, qtbot: QtBot, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[AboutDialog] = []
        original = AboutDialog.exec

        def _capture(self: AboutDialog) -> int:
            opened.append(self)
            return 0

        monkeypatch.setattr(AboutDialog, "exec", _capture)
        window._on_about()
        monkeypatch.setattr(AboutDialog, "exec", original)
        assert len(opened) == 1

    def test_help_handler_opens_window(
        self, qtbot: QtBot, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[HelpWindow] = []

        def _capture(self: HelpWindow) -> int:
            opened.append(self)
            return 0

        monkeypatch.setattr(HelpWindow, "exec", _capture)
        window._on_help_contents()
        assert len(opened) == 1


class TestAboutDialog:
    """The About dialog shows version and the maintained link set, offline."""

    def test_shows_resolved_version(self, qtbot: QtBot, _no_network: None) -> None:
        dialog = AboutDialog()
        qtbot.addWidget(dialog)
        assert payette.__version__ in dialog._version_label.text()

    def test_lists_expected_link_groups(self, qtbot: QtBot) -> None:
        dialog = AboutDialog()
        qtbot.addWidget(dialog)
        # Every configured link URL appears somewhere in the dialog's labels.
        texts = " ".join(child.text() for child in dialog.findChildren(type(dialog._version_label)))
        assert about_links.REPO_URL in texts
        for group in about_links.LINK_GROUPS:
            for _label, url in group.links:
                assert url in texts

    def test_has_cra_and_revenu_quebec_groups(self) -> None:
        titles = [group.title for group in about_links.LINK_GROUPS]
        assert any("CRA" in t or "Canada Revenue" in t for t in titles)
        assert any("Québec" in t or "Quebec" in t for t in titles)

    def test_no_network_on_open(self, qtbot: QtBot, _no_network: None) -> None:
        dialog = AboutDialog()
        qtbot.addWidget(dialog)  # constructing it must make no outbound connection

    def test_external_link_opens_system_browser(
        self, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(
            "payette.ui.dialogs.about_dialog.QDesktopServices.openUrl",
            lambda url: opened.append(url.toString()) or True,
        )
        dialog = AboutDialog()
        qtbot.addWidget(dialog)
        dialog._open_external(about_links.REPO_URL)
        assert opened == [about_links.REPO_URL]


class TestAboutLinksStructure:
    """Structural (no-network) checks on the centralised external-link constants.

    These do not open the live sites — the correctness of each destination is
    confirmed by a human in a browser. They guard that every
    constant stays present and well-formed ``https://`` so a future edit cannot
    silently blank a link or introduce a non-secure/relative URL.
    """

    def _all_urls(self) -> list[str]:
        urls = [about_links.REPO_URL]
        for group in about_links.LINK_GROUPS:
            urls.extend(url for _label, url in group.links)
        return urls

    def test_every_url_is_nonempty_https(self) -> None:
        for url in self._all_urls():
            assert url.startswith("https://"), url
            # A bare scheme with no host is malformed.
            assert len(url) > len("https://"), url

    def test_every_link_has_a_nonempty_label(self) -> None:
        for group in about_links.LINK_GROUPS:
            assert group.title.strip() != ""
            for label, _url in group.links:
                assert label.strip() != "", _url

    def test_link_groups_and_urls_are_unique(self) -> None:
        titles = [group.title for group in about_links.LINK_GROUPS]
        assert len(titles) == len(set(titles)), "duplicate link-group titles"
        urls = self._all_urls()
        assert len(urls) == len(set(urls)), "duplicate external URLs"

    def test_expected_link_count(self) -> None:
        # Guards accidental loss of a link: 5 CRA + 3 Revenu Québec + 1 repo.
        total = 1 + sum(len(group.links) for group in about_links.LINK_GROUPS)
        assert total == 9


class TestHelpWindow:
    """The Help window lists topics and renders bundled offline pages."""

    def test_lists_all_topics(self, qtbot: QtBot, _no_network: None) -> None:
        window = HelpWindow()
        qtbot.addWidget(window)
        assert window._topics.count() == len(TOPICS)

    def test_renders_first_page(self, qtbot: QtBot, _no_network: None) -> None:
        window = HelpWindow()
        qtbot.addWidget(window)
        # The first topic loads automatically; its content pane is non-empty.
        assert window._topics.currentRow() == 0
        assert window._browser.toPlainText().strip() != ""

    def test_selecting_topic_loads_its_page(self, qtbot: QtBot, _no_network: None) -> None:
        window = HelpWindow()
        qtbot.addWidget(window)
        window._topics.setCurrentRow(window._topics.count() - 1)
        assert window._browser.toPlainText().strip() != ""

    def test_all_topic_pages_exist(self) -> None:
        from payette.paths import help_assets_dir

        help_dir = help_assets_dir()
        for topic in TOPICS:
            assert (help_dir / topic.filename).is_file(), topic.filename

    def test_external_link_defers_to_system_browser(
        self, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtCore import QUrl

        opened: list[str] = []
        monkeypatch.setattr(
            "payette.ui.dialogs.help_window.QDesktopServices.openUrl",
            lambda url: opened.append(url.toString()) or True,
        )
        window = HelpWindow()
        qtbot.addWidget(window)
        window._on_anchor_clicked(QUrl("https://www.canada.ca/"))
        assert opened == ["https://www.canada.ca/"]

    def test_no_network_on_open(self, qtbot: QtBot, _no_network: None) -> None:
        window = HelpWindow()
        qtbot.addWidget(window)  # loading a bundled page must make no connection


class TestFieldTooltips:
    """A sample of key input fields across the forms carry non-empty tooltips."""

    def test_employer_fields_have_tooltips(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployerDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog.legal_name_edit.toolTip() != ""
        assert dialog.business_number_edit.toolTip() != ""
        assert dialog.remitter_type_edit.toolTip() != ""

    def test_employee_fields_have_tooltips(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = EmployeeDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog.sin_field.toolTip() != ""
        assert dialog.province_of_employment_combo.toolTip() != ""
        assert dialog.td1_federal_spin.toolTip() != ""
        # The claim-code and exempt fields also carry a longer "What's This?".
        assert dialog.td1_federal_spin.whatsThis() != ""
        assert dialog.cpp_exempt_reason_combo.whatsThis() != ""
        # Newer TD1 fields carry tooltips too.
        assert dialog.prescribed_zone_field.toolTip() != ""
        assert dialog.on_dependants_spin.toolTip() != ""

    def test_settings_fields_have_tooltips(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        assert dialog.payment_default_combo.toolTip() != ""
        assert dialog.default_bank_format_combo.toolTip() != ""

    def test_help_text_strings_are_nonempty(self) -> None:
        # Every mapped tooltip string is a non-empty one-liner.
        for form in (
            help_text.EMPLOYER,
            help_text.EMPLOYEE,
            help_text.SETTINGS,
            help_text.ROE,
            help_text.T4A,
            help_text.VAULT,
        ):
            for key, value in form.items():
                assert value.strip() != "", key
