"""pytest-qt tests for the unlock / setup / security UI (headless).

Covers the first-run setup dialog, the unlock dialog (including wrong-password
retry), the Settings Security tab, and the main window's Open/Close lock flow.
Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from pytestqt.qtbot import QtBot

from payette.db import gate
from payette.paths import AppPaths, ensure_app_dirs
from payette.security import VaultSession
from payette.ui import main_window as main_window_module
from payette.ui.dialogs import SettingsDialog
from payette.ui.dialogs.vault_dialogs import SetupProtectionDialog, UnlockDialog
from payette.ui.main_window import IDLE_LOCK_SETTING, LAST_VAULT_SETTING, MainWindow

_PASSWORD = "a strong enough passphrase"


@pytest.fixture(autouse=True)
def _no_blocking_modals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the blocking message boxes / input dialogs so headless tests proceed."""
    from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("", False))
    # Default: the file picker is "cancelled" — individual tests override to return
    # a chosen vault path when they exercise the pick-a-different-file flow.
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("", ""))


@pytest.fixture
def gated(app_paths: AppPaths) -> Iterator[AppPaths]:
    """Enable the vault gate over the isolated paths for the duration of a test."""
    ensure_app_dirs(app_paths)
    gate.enable()
    try:
        yield app_paths
    finally:
        gate.disable()


@pytest.fixture
def fresh_session(gated: AppPaths) -> Iterator[VaultSession]:
    session = VaultSession(gated)
    try:
        yield session
    finally:
        session._lock.release()
        gate.clear_active_database()


class TestSetupProtectionDialog:
    def test_matching_strong_password_creates_vault(
        self, qtbot: QtBot, fresh_session: VaultSession
    ) -> None:
        dialog = SetupProtectionDialog(fresh_session)
        qtbot.addWidget(dialog)
        dialog.password_field.setText(_PASSWORD)
        dialog.confirm_field.setText(_PASSWORD)
        dialog._on_create()
        assert dialog.result() == dialog.DialogCode.Accepted
        assert fresh_session.is_unlocked()
        assert fresh_session.vault_exists()

    def test_mismatched_passwords_show_error(
        self, qtbot: QtBot, fresh_session: VaultSession
    ) -> None:
        dialog = SetupProtectionDialog(fresh_session)
        qtbot.addWidget(dialog)
        dialog.password_field.setText(_PASSWORD)
        dialog.confirm_field.setText("something else entirely")
        dialog._on_create()
        assert dialog.result() != dialog.DialogCode.Accepted
        assert "do not match" in dialog._error_label.text()
        assert not fresh_session.vault_exists()

    def test_weak_password_shows_error(self, qtbot: QtBot, fresh_session: VaultSession) -> None:
        dialog = SetupProtectionDialog(fresh_session)
        qtbot.addWidget(dialog)
        dialog.password_field.setText("short")
        dialog.confirm_field.setText("short")
        dialog._on_create()
        assert dialog.result() != dialog.DialogCode.Accepted
        assert dialog._error_label.text()
        assert not fresh_session.vault_exists()


class TestUnlockDialog:
    def test_correct_password_unlocks(self, qtbot: QtBot, gated: AppPaths) -> None:
        setup = VaultSession(gated)
        setup.create(_PASSWORD)
        setup.close()

        session = VaultSession(gated)
        dialog = UnlockDialog(session)
        qtbot.addWidget(dialog)
        dialog.password_field.setText(_PASSWORD)
        dialog._on_unlock()
        assert dialog.result() == dialog.DialogCode.Accepted
        assert session.is_unlocked()
        assert dialog.outcome is not None and dialog.outcome.recovered is False
        session.close()

    def test_wrong_password_stays_open_with_error(self, qtbot: QtBot, gated: AppPaths) -> None:
        setup = VaultSession(gated)
        setup.create(_PASSWORD)
        setup.close()

        session = VaultSession(gated)
        dialog = UnlockDialog(session)
        qtbot.addWidget(dialog)
        dialog.password_field.setText("wrong password here")
        dialog._on_unlock()
        assert dialog.result() != dialog.DialogCode.Accepted
        assert "Incorrect password" in dialog._error_label.text()
        assert not session.is_unlocked()


class TestSecurityTab:
    def test_security_tab_present_only_with_session(
        self, qtbot: QtBot, fresh_session: VaultSession
    ) -> None:
        fresh_session.create(_PASSWORD)
        with_session = SettingsDialog(session=fresh_session)
        qtbot.addWidget(with_session)
        tabs = [with_session._tabs.tabText(i) for i in range(with_session._tabs.count())]
        assert tabs == ["General", "Pay Schedule", "Security"]

        without_session = SettingsDialog()
        qtbot.addWidget(without_session)
        tabs2 = [without_session._tabs.tabText(i) for i in range(without_session._tabs.count())]
        assert tabs2 == ["General", "Pay Schedule"]

    def test_change_password_updates_the_vault(
        self, qtbot: QtBot, fresh_session: VaultSession
    ) -> None:
        fresh_session.create(_PASSWORD)
        dialog = SettingsDialog(session=fresh_session)
        qtbot.addWidget(dialog)
        dialog.current_password_field.setText(_PASSWORD)
        dialog.new_password_field.setText("the replacement passphrase")
        dialog.confirm_password_field.setText("the replacement passphrase")
        dialog._on_change_password()

        fresh_session.close()
        # Old password no longer works; the new one does.
        reopened = VaultSession(fresh_session._paths)
        from payette.security import AuthenticationError

        with pytest.raises(AuthenticationError):
            reopened.open(_PASSWORD)
        reopened.open("the replacement passphrase")
        reopened.close()

    def test_idle_lock_preference_saved(self, qtbot: QtBot, fresh_session: VaultSession) -> None:
        from PySide6.QtCore import QSettings

        store = QSettings("Payette", "Payette")
        store.setValue(IDLE_LOCK_SETTING, 0)
        store.sync()
        fresh_session.create(_PASSWORD)
        dialog = SettingsDialog(session=fresh_session)
        qtbot.addWidget(dialog)
        dialog.idle_lock_check.setChecked(True)
        dialog.idle_lock_minutes_spin.setValue(15)
        dialog._on_save()
        assert int(QSettings("Payette", "Payette").value(IDLE_LOCK_SETTING)) == 15
        store.setValue(IDLE_LOCK_SETTING, 0)
        store.sync()


class _FakeSetupDialog:
    """Stand-in for SetupProtectionDialog that creates the vault on exec()."""

    def __init__(self, session: VaultSession, parent: object = None) -> None:
        self._session = session

    def exec(self) -> int:
        from PySide6.QtWidgets import QDialog

        self._session.create(_PASSWORD)
        return QDialog.DialogCode.Accepted


class _FakeUnlockDialog:
    """Stand-in for UnlockDialog that opens the selected vault on exec()."""

    def __init__(self, session: VaultSession, parent: object = None) -> None:
        self._session = session
        self.outcome = None

    def exec(self) -> int:
        from PySide6.QtWidgets import QDialog

        self.outcome = self._session.open(_PASSWORD)
        return QDialog.DialogCode.Accepted


class TestAutoOpenAndFilePicker:
    def _remember(self, path: object) -> None:
        from PySide6.QtCore import QSettings

        store = QSettings("Payette", "Payette")
        store.setValue(LAST_VAULT_SETTING, str(path))
        store.sync()

    def test_auto_open_reopens_remembered_vault(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        setup = VaultSession(gated)
        setup.create(_PASSWORD)
        setup.close()
        self._remember(gated.vault_path)

        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(main_window_module, "UnlockDialog", _FakeUnlockDialog)
        window.attempt_auto_open()

        assert session.is_unlocked()
        assert window._employer_action.isEnabled()
        session.close()

    def test_auto_open_is_a_noop_when_no_vault_exists(self, qtbot: QtBot, gated: AppPaths) -> None:
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        window.attempt_auto_open()
        assert not session.is_unlocked()

    def test_auto_open_falls_back_to_legacy_pdb_beside_default(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Backlog #9 backward compat: a vault created before the rename sits at the
        # default location as payette.pdb with no .paydb present (e.g. carried to a
        # fresh machine). Auto-open must still find and offer it.
        legacy = gated.vault_path.with_suffix(".pdb")  # payette.pdb beside the default
        maker = VaultSession(gated)
        maker.select_vault(legacy)
        maker.create(_PASSWORD)
        maker.close()
        assert not gated.vault_path.exists()  # no .paydb default present

        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(main_window_module, "UnlockDialog", _FakeUnlockDialog)
        window.attempt_auto_open()

        assert session.is_unlocked()
        assert session.vault_path == legacy
        session.close()

    def test_open_can_pick_a_different_vault_file(
        self, qtbot: QtBot, gated: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A portable vault at a non-default location.
        alt = tmp_path / "portable.pdb"
        maker = VaultSession(gated)
        maker.select_vault(alt)
        maker.create(_PASSWORD)
        maker.close()

        from PySide6.QtWidgets import QFileDialog

        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(alt), ""))
        monkeypatch.setattr(main_window_module, "UnlockDialog", _FakeUnlockDialog)
        window._open_db_action.trigger()

        assert session.is_unlocked()
        assert session.vault_path == alt
        session.close()

    def test_open_offers_first_run_when_remembered_vault_missing(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Regression: a remembered vault path whose file was deleted must not
        # block first-run setup when the picker is cancelled — otherwise the
        # operator can no longer create a database.
        self._remember(gated.vault_path.parent / "was_deleted.pdb")
        assert not gated.vault_path.exists()

        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)
        window._open_db_action.trigger()  # picker cancelled by default stub

        assert session.is_unlocked()
        session.close()

    def test_open_remembers_the_vault_for_next_launch(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtCore import QSettings

        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        # Picker cancelled (default stub) + no vault yet -> first-run setup path.
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)
        window._open_db_action.trigger()

        assert session.is_unlocked()
        remembered = QSettings("Payette", "Payette").value(LAST_VAULT_SETTING)
        assert remembered == str(session.vault_path)
        session.close()


class TestNewDatabase:
    """File → New Database… — create a fresh vault at a chosen location."""

    def test_creates_vault_at_chosen_path(
        self, qtbot: QtBot, gated: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QFileDialog

        target = tmp_path / "brand_new.pdb"
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)

        window._new_db_action.trigger()

        assert session.is_unlocked()
        assert session.vault_path == target
        assert target.exists()
        # Remembered for next launch, like the open flow.
        assert QSettings("Payette", "Payette").value(LAST_VAULT_SETTING) == str(target)
        session.close()

    def test_appends_paydb_suffix_when_missing(
        self, qtbot: QtBot, gated: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A new vault with no typed extension defaults to .paydb.
        from PySide6.QtWidgets import QFileDialog

        chosen = tmp_path / "no_extension"
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(chosen), ""))
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)

        window._new_db_action.trigger()

        assert session.vault_path == chosen.with_suffix(".paydb")
        assert chosen.with_suffix(".paydb").exists()
        session.close()

    def test_keeps_explicitly_typed_legacy_pdb_extension(
        self, qtbot: QtBot, gated: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # An operator who explicitly types a legacy .pdb name keeps it (not forced
        # to .paydb) — only a missing/unknown extension defaults to .paydb.
        from PySide6.QtWidgets import QFileDialog

        chosen = tmp_path / "legacy_vault.pdb"
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(chosen), ""))
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)

        window._new_db_action.trigger()

        assert session.vault_path == chosen  # kept as .pdb
        assert chosen.exists()
        session.close()

    def test_default_vault_uses_paydb_extension(self, gated: AppPaths) -> None:
        # The default vault beside the exe is now payette.paydb.
        assert VaultSession(gated).default_vault_path.suffix == ".paydb"
        assert VaultSession(gated).default_vault_path.name == "payette.paydb"

    def test_cancelled_picker_creates_nothing(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtWidgets import QFileDialog

        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: ("", ""))

        window._new_db_action.trigger()

        assert not session.is_unlocked()

    def test_disabled_while_unlocked(
        self, qtbot: QtBot, gated: AppPaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtWidgets import QFileDialog

        target = tmp_path / "first.pdb"
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        assert window._new_db_action.isEnabled()  # enabled while locked

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)
        window._new_db_action.trigger()

        assert session.is_unlocked()
        assert not window._new_db_action.isEnabled()  # disabled while unlocked
        session.close()


class TestMainWindowLockFlow:
    def test_open_then_close_toggles_menus(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        assert not window._employer_action.isEnabled()

        # First run: no vault yet -> setup dialog path (faked to create the vault).
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)
        window._open_db_action.trigger()

        assert session.is_unlocked()
        assert window._employer_action.isEnabled()
        assert not window._open_db_action.isEnabled()
        assert window._close_db_action.isEnabled()

        window._close_db_action.trigger()
        assert not session.is_unlocked()
        assert not window._employer_action.isEnabled()
        assert window._open_db_action.isEnabled()
        assert not session.working_db_path.exists()

    def test_close_on_window_close_seals_and_wipes(
        self, qtbot: QtBot, gated: AppPaths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = VaultSession(gated)
        window = MainWindow(session)
        qtbot.addWidget(window)
        monkeypatch.setattr(main_window_module, "SetupProtectionDialog", _FakeSetupDialog)
        window._open_db_action.trigger()
        assert session.is_unlocked()

        window.close()
        assert not session.is_unlocked()
        assert not session.working_db_path.exists()
