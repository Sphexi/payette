"""pytest-qt smoke tests for ``src/payette/ui/main_window.py``.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``
before any PySide6 import can construct a ``QApplication``).

Covers the acceptance point "a minimal pytest-qt smoke test that the
main window constructs and shows", plus the menu structure and the *Tools ->
Download CRA Edition…* action. The action opens the
edition-selection dialog and, on accept, dispatches the download onto a worker
thread (skipping editions already installed).
"""

from __future__ import annotations

from datetime import date

import pytest
from pytestqt.qtbot import QtBot

from payette.engine import downloader
from payette.ui import main_window as main_window_module
from payette.ui.main_window import MainWindow


@pytest.fixture
def window(qtbot: QtBot) -> MainWindow:
    """A constructed, qtbot-managed MainWindow, not yet shown."""
    win = MainWindow()
    qtbot.addWidget(win)
    return win


class TestMainWindowConstruction:
    """The window builds and can be shown headlessly."""

    def test_constructs_and_shows(self, qtbot: QtBot, window: MainWindow) -> None:
        with qtbot.waitExposed(window):
            window.show()

        assert window.isVisible()
        # The window launches with the database locked, so the
        # title carries the lock state.
        assert window.windowTitle().startswith("Payette")
        assert "Locked" in window.windowTitle()

    def test_status_bar_reports_locked_on_launch(self, window: MainWindow) -> None:
        # The app opens with the vault locked and prompts the operator to unlock.
        assert "locked" in window.statusBar().currentMessage().lower()

    def test_data_menus_disabled_while_locked(self, window: MainWindow) -> None:
        # Data-bearing actions are disabled until the vault is unlocked; the CRA
        # download (which does not touch the database) stays available.
        assert not window._employer_action.isEnabled()
        assert not window._new_pay_run_action.isEnabled()
        assert window._open_db_action.isEnabled()
        assert not window._close_db_action.isEnabled()
        assert window._download_cra_action.isEnabled()

    def test_has_application_and_menu_icons(self, window: MainWindow) -> None:
        # The window carries the brand app icon, and every Windows-menu
        # panel entry carries its panel-specific glyph (not the generic Qt logo).
        assert not window.windowIcon().isNull()
        assert window._panel_menu_actions
        for _panel_id, action in window._panel_menu_actions:
            assert not action.icon().isNull()


class TestMenuStructure:
    """The menu bar: File and Tools."""

    def test_file_and_tools_menus_exist(self, window: MainWindow) -> None:
        titles = [action.text() for action in window.menuBar().actions()]
        assert "&File" in titles
        assert "&Tools" in titles

    def test_download_cra_edition_action_exists_under_tools(self, window: MainWindow) -> None:
        assert window._download_cra_action.text() == "Download CRA Edition…"


class TestReportsMenuWiring:
    """The Reports menu, built data-driven from ``_REPORTS_MENU``.

    Verifies the table-driven build preserves the previous behaviour: one action
    per report row in order, each triggering :meth:`MainWindow._open_report` with
    the row's panel id (the reports are modeless MDI panels), and
    every report action gated as a data action (disabled while locked).
    """

    def test_report_actions_match_table_order_and_texts(self, window: MainWindow) -> None:
        expected = [entry for entry in MainWindow._REPORTS_MENU if entry is not None]
        assert len(window._report_actions) == len(expected)
        for action, (text, _panel_id) in zip(window._report_actions, expected, strict=True):
            assert action.text() == text

    def test_triggering_each_action_opens_its_panel(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(window, "_open_report", calls.append)
        expected = [entry for entry in MainWindow._REPORTS_MENU if entry is not None]
        for action in window._report_actions:
            # Enabled only while unlocked; enable here so trigger() fires the slot
            # (the real panel is stubbed via the patched _open_report above).
            action.setEnabled(True)
            action.trigger()
        assert calls == [panel_id for _text, panel_id in expected]

    def test_report_actions_are_gated_data_actions(self, window: MainWindow) -> None:
        # Locked on launch: every report action is disabled and included in the
        # data-action gate.
        for action in window._report_actions:
            assert not action.isEnabled()
            assert action in window._data_actions


class _FakeDialog:
    """Stand-in for ``EditionDownloadDialog`` that returns a fixed selection."""

    def __init__(self, accepted: bool, label: str = "2026-01") -> None:
        self._accepted = accepted
        self._label = label

    def exec(self) -> int:
        from PySide6.QtWidgets import QDialog

        return QDialog.DialogCode.Accepted if self._accepted else QDialog.DialogCode.Rejected

    def selected_label(self) -> str:
        return self._label

    def selected_effective_start(self) -> date:
        return date(2026, 1, 1)


class TestDownloadCraEditionAction:
    """The wired *Tools -> Download CRA Edition…* handler."""

    def test_manifest_is_populated(self) -> None:
        assert downloader.MANIFEST_POPULATED is True
        assert len(downloader.CRA_CSV_MANIFEST) == 21

    def test_accepting_dialog_dispatches_download(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Accepting the dialog for a not-yet-installed edition dispatches the
        # download with the chosen label + effective date.
        monkeypatch.setattr(
            main_window_module, "EditionDownloadDialog", lambda parent=None: _FakeDialog(True)
        )
        monkeypatch.setattr(main_window_module, "get_edition", lambda *a, **k: None)
        dispatched: list[tuple[str, date]] = []
        monkeypatch.setattr(
            window, "_start_edition_download", lambda label, eff: dispatched.append((label, eff))
        )

        window._download_cra_action.trigger()

        assert dispatched == [("2026-01", date(2026, 1, 1))]

    def test_cancelling_dialog_dispatches_nothing(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            main_window_module, "EditionDownloadDialog", lambda parent=None: _FakeDialog(False)
        )
        monkeypatch.setattr(main_window_module, "get_edition", lambda *a, **k: None)
        dispatched: list[object] = []
        monkeypatch.setattr(window, "_start_edition_download", lambda *a: dispatched.append(a))

        window._download_cra_action.trigger()

        assert dispatched == []
        assert "cancelled" in window.statusBar().currentMessage()

    def test_download_while_locked_skips_db_reconcile_and_dispatches(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The registration/overwrite reconcile reads the vault DB, so
        # it is skipped while locked — a locked download just fetches. get_edition
        # must not even be called (it would fail with no DB open).
        monkeypatch.setattr(
            main_window_module, "EditionDownloadDialog", lambda parent=None: _FakeDialog(True)
        )

        def _boom(*_a: object, **_k: object) -> object:
            raise AssertionError("get_edition must not be called while locked")

        monkeypatch.setattr(main_window_module, "get_edition", _boom)
        dispatched: list[tuple[object, ...]] = []
        monkeypatch.setattr(
            window,
            "_start_edition_download",
            lambda label, eff, **kw: dispatched.append((label, eff, kw)),
        )

        assert not window._session.is_unlocked()
        window._download_cra_action.trigger()

        assert dispatched == [("2026-01", date(2026, 1, 1), {})]
