# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Payette main application window (``QMainWindow``).

A native window with the full menu bar (File, Manage, Payroll, Imports,
Remittances, Year-End, Reports, Tools, Help) and a status bar. The *Help* menu
(About + the offline topic-based Help window) touches no data and stays
available even while the vault is locked. The window launches with the
encrypted database **locked**: the data menus are disabled and
*File → Open Database…* unlocks the vault (or, on first run, sets up protection).
*File → New Database…* creates a fresh, empty vault at a chosen location and sets
its master password. *File → Close Database* re-encrypts and locks it. All
data-bearing menus enable only while the vault is open.

The *Tools → Download CRA Edition…* action opens the
:class:`~payette.ui.dialogs.EditionDownloadDialog` and dispatches the download
onto a :class:`payette.ui.workers.Worker`; it does not need the database and stays
available while locked.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtCore import QEvent, QSettings, QThreadPool, QTimer
from PySide6.QtGui import QAction, QCloseEvent
from PySide6.QtWidgets import QDialog, QFileDialog, QMainWindow, QMessageBox

from payette.config import get_settings
from payette.engine import downloader
from payette.engine.edition_index import EditionOffer
from payette.engine.editions import get_edition, list_editions
from payette.engine.tax_config import TAX_CONFIG_FILENAME
from payette.logging import get_logger
from payette.paths import KNOWN_VAULT_EXTS, LEGACY_VAULT_EXTS, VAULT_EXT, get_paths
from payette.security import VaultError, VaultSession
from payette.security.config_signing import STATUS_VERIFIED
from payette.services import seed_default_settings
from payette.services.tax_config_service import (
    ConfigImportError,
    ConfigVerificationError,
    ImportResult,
    TaxConfigAdminError,
    bundled_edition_offers,
    fetch_config_from_repo,
    fetch_edition_index,
    finalized_run_count,
    import_config_file,
    read_config_file,
    register_from_disk,
    unregistered_on_disk,
)
from payette.ui.dialogs import (
    AboutDialog,
    EditionDownloadDialog,
    EmployerDialog,
    HelpWindow,
    ImportFileDialog,
    ManualImportDialog,
    PayRunDialog,
    SettingsDialog,
    SetupProtectionDialog,
    UnlockDialog,
)
from payette.ui.event_bus import get_event_bus
from payette.ui.icons import app_icon, panel_icon
from payette.ui.panel_registry import WINDOWS_MENU_GROUPS
from payette.ui.views import EmployeeListDialog
from payette.ui.workers import Worker
from payette.ui.workspace import Workspace

_logger = get_logger("payette.ui.main_window")

# Initial window size (logical pixels). A comfortable default for the desktop
# forms and table views added in later sessions.
_DEFAULT_WIDTH = 1024
_DEFAULT_HEIGHT = 768

_DOWNLOAD_DIALOG_TITLE = "Download CRA Edition"
_UPDATE_CONFIG_TITLE = "Update Tax Configuration"

# QSettings key for the opt-in idle auto-lock timeout (minutes; 0 disables it).
IDLE_LOCK_SETTING = "security/idle_lock_minutes"

# QSettings key remembering the last vault the operator opened, so the app can
# offer to reopen it automatically on the next launch.
LAST_VAULT_SETTING = "database/last_vault_path"

# File-dialog filters for the vault picker. *New* vaults default to
# the current ``.paydb``; *Open* also accepts legacy ``.pdb`` vaults so an existing
# file (or one carried from an older install) still shows up in the picker.
_VAULT_SAVE_FILTER = f"Payette database (*{VAULT_EXT});;All files (*)"
_VAULT_OPEN_FILTER = (
    "Payette database (" + " ".join(f"*{ext}" for ext in KNOWN_VAULT_EXTS) + ");;All files (*)"
)

# Bounded wait (ms) for background workers to finish during shutdown, after the
# database has been sealed, so threads tear down cleanly without hanging on a slow
# in-flight download.
_SHUTDOWN_WORKER_WAIT_MS = 3000


def _fetch_edition_index_or_refusal() -> tuple[EditionOffer, ...] | ConfigVerificationError:
    """Fetch the edition catalogue, returning a verification refusal instead of raising it."""
    try:
        return fetch_edition_index()
    except ConfigVerificationError as exc:
        return exc


class MainWindow(QMainWindow):
    """Payette's top-level window: menu bar, status bar, and lock lifecycle."""

    # Reports menu catalogue: one ``(action text, panel id)`` row per report,
    # with ``None`` inserting a separator to preserve the grouped layout. The
    # menu and its single shared handler (:meth:`_open_report`) are built from
    # this table in a loop, so each report is one data row. Each action opens
    # (or focuses) the report's modeless MDI panel rather than a modal dialog.
    _REPORTS_MENU: tuple[tuple[str, str] | None, ...] = (
        ("Employee Roster…", "report_roster"),
        ("Employee Detail…", "report_employee_detail"),
        None,
        ("Payroll Register…", "report_register"),
        ("Payroll Summary…", "report_payroll_summary"),
        ("Payment Register…", "report_payment_register"),
        None,
        ("Payroll Journal…", "report_journal"),
        ("General Ledger…", "report_general_ledger"),
        ("Trial Balance…", "report_trial_balance"),
        ("Cost of Labour…", "report_cost_of_labour"),
        None,
        ("Remittance Recap…", "report_remittance_recap"),
        ("T4 Reconciliation…", "report_t4_reconciliation"),
    )

    def __init__(self, session: VaultSession | None = None) -> None:
        """Build the main window, its menus, and its status bar.

        Args:
            session: The vault session driving lock/unlock. When omitted (tests) a
                locked session is created from the resolved paths; the data menus
                stay disabled until it is opened.
        """
        super().__init__()
        # Opt-in idle auto-lock: a single-shot timer re-armed on user activity.
        # Created first because the event() override references it, and building
        # the window (setWindowTitle etc.) dispatches Qt events immediately.
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.timeout.connect(self._on_idle_timeout)

        self._session = session if session is not None else VaultSession(get_paths())
        self.setWindowTitle("Payette")
        # Application/brand icon — the window, taskbar, and alt-tab
        # entry, replacing the default Qt logo. Full-color; no theme dependency.
        self.setWindowIcon(app_icon())
        self.resize(_DEFAULT_WIDTH, _DEFAULT_HEIGHT)
        # Holds the in-flight download Worker, if any (see the note where it is
        # assigned in _start_edition_download).
        self._active_download_worker: Worker | None = None
        # Holds the in-flight repo tax-config fetch Worker, if any.
        self._active_fetch_worker: Worker | None = None
        # Data-menu actions disabled while the vault is locked.
        self._data_actions: list[QAction] = []
        # The MDI workspace is the central widget. It starts empty — panels read
        # the (gated) database, so they are only populated on unlock
        # (_finish_open) and cleared on lock (_lock_database / closeEvent).
        self._workspace = Workspace(self)
        self.setCentralWidget(self._workspace)
        self._build_menus()
        # Any data-change signal re-tints the Windows-menu panel glyphs
        # (a theme switch recolors them). The workspace refreshes its own open
        # panels through a separate bus connection. Qt drops both connections when
        # the objects are destroyed.
        get_event_bus().connect_all(self._retint_panel_menu_icons)
        self._update_lock_ui()

    def _build_menus(self) -> None:
        """Create the File, Manage, and Tools menus and their actions."""
        menu_bar = self.menuBar()

        file_menu = menu_bar.addMenu("&File")
        self._new_db_action = QAction("&New Database…", self)
        self._new_db_action.setShortcut("Ctrl+N")
        self._new_db_action.triggered.connect(self._on_new_database)
        file_menu.addAction(self._new_db_action)

        self._open_db_action = QAction("&Open Database…", self)
        self._open_db_action.setShortcut("Ctrl+O")
        self._open_db_action.triggered.connect(self._on_open_database)
        file_menu.addAction(self._open_db_action)

        self._close_db_action = QAction("&Close Database", self)
        self._close_db_action.setShortcut("Ctrl+W")
        self._close_db_action.triggered.connect(self._on_close_database)
        file_menu.addAction(self._close_db_action)

        file_menu.addSeparator()
        exit_action = QAction("E&xit", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        # Manage menu — the data-management entry points.
        manage_menu = menu_bar.addMenu("&Manage")
        self._employer_action = QAction("Employer Profile…", self)
        self._employer_action.triggered.connect(self._on_manage_employer)
        manage_menu.addAction(self._employer_action)

        self._employees_action = QAction("Employees…", self)
        self._employees_action.triggered.connect(self._on_manage_employees)
        manage_menu.addAction(self._employees_action)

        manage_menu.addSeparator()
        self._settings_action = QAction("Application Settings…", self)
        self._settings_action.triggered.connect(self._on_manage_settings)
        manage_menu.addAction(self._settings_action)

        # Payroll menu — the native pay-run entry point.
        payroll_menu = menu_bar.addMenu("&Payroll")
        self._new_pay_run_action = QAction("New Pay Run…", self)
        self._new_pay_run_action.triggered.connect(self._on_new_pay_run)
        payroll_menu.addAction(self._new_pay_run_action)

        # Imports menu — the historical/imported-entry entry points.
        imports_menu = menu_bar.addMenu("&Imports")
        self._manual_import_action = QAction("Manual Entry…", self)
        self._manual_import_action.triggered.connect(self._on_manual_import)
        imports_menu.addAction(self._manual_import_action)

        self._import_csv_action = QAction("Import from CSV…", self)
        self._import_csv_action.triggered.connect(self._on_import_csv)
        imports_menu.addAction(self._import_csv_action)

        self._import_qb_action = QAction("Import from QuickBooks…", self)
        self._import_qb_action.triggered.connect(self._on_import_quickbooks)
        imports_menu.addAction(self._import_qb_action)

        imports_menu.addSeparator()
        self._manage_batches_action = QAction("Manage Import Batches…", self)
        self._manage_batches_action.triggered.connect(self._on_manage_batches)
        imports_menu.addAction(self._manage_batches_action)

        # Remittances menu — the source-deduction remittance tracker and the
        # Revenu Québec remittance tracker.
        remittances_menu = menu_bar.addMenu("&Remittances")
        self._remittances_action = QAction("View Remittances (CRA)…", self)
        self._remittances_action.triggered.connect(self._on_view_remittances)
        remittances_menu.addAction(self._remittances_action)

        self._rq_remittances_action = QAction("View Quebec Remittances…", self)
        self._rq_remittances_action.triggered.connect(self._on_view_rq_remittances)
        remittances_menu.addAction(self._rq_remittances_action)

        # Year-End menu — the T4 slips/summary/XML and the ROE.
        year_end_menu = menu_bar.addMenu("&Year-End")
        self._year_end_action = QAction("T4 Slips && XML…", self)
        self._year_end_action.triggered.connect(self._on_year_end)
        year_end_menu.addAction(self._year_end_action)

        self._t4a_action = QAction("T4A Slips && XML…", self)
        self._t4a_action.triggered.connect(self._on_t4a)
        year_end_menu.addAction(self._t4a_action)

        self._roe_action = QAction("Record of Employment…", self)
        self._roe_action.triggered.connect(self._on_record_of_employment)
        year_end_menu.addAction(self._roe_action)

        # Reports menu — the read-only reporting catalogue. Each action
        # opens a modal report dialog (filters · table · uniform export picker),
        # built from the ``_REPORTS_MENU`` table so every report is one data row.
        reports_menu = menu_bar.addMenu("&Reports")
        self._report_actions: list[QAction] = []
        for entry in self._REPORTS_MENU:
            if entry is None:
                reports_menu.addSeparator()
                continue
            text, panel_id = entry
            action = QAction(text, self)
            # Default args bind the current panel id (avoiding the late-binding
            # closure trap) and swallow the ``triggered`` bool.
            action.triggered.connect(lambda _checked=False, pid=panel_id: self._open_report(pid))
            reports_menu.addAction(action)
            self._report_actions.append(action)

        # Windows menu — open/focus every workspace panel (grouped by domain)
        # and arrange them. Panels read the database, so these actions
        # are gated with the vault lock. Each section is introduced by a disabled
        # header row and separated from the next by a divider.
        windows_menu = menu_bar.addMenu("&Windows")
        self._windows_actions: list[QAction] = []
        # Panel entries keyed by id so their icons can be re-tinted on a theme
        # switch, mirroring the per-panel title-bar glyphs.
        self._panel_menu_actions: list[tuple[str, QAction]] = []
        for section_index, (section, rows) in enumerate(WINDOWS_MENU_GROUPS):
            if section_index:
                windows_menu.addSeparator()
            header = QAction(section, self)
            header.setEnabled(False)  # a non-clickable section label
            windows_menu.addAction(header)
            for panel_id, label in rows:
                action = QAction(label, self)
                action.setIcon(panel_icon(panel_id))
                action.triggered.connect(
                    lambda _checked=False, pid=panel_id: self._workspace.open_panel(pid)
                )
                windows_menu.addAction(action)
                self._windows_actions.append(action)
                self._panel_menu_actions.append((panel_id, action))
        windows_menu.addSeparator()
        for text, slot in (
            ("Tile", self._workspace.tileSubWindows),
            ("Cascade", self._workspace.cascadeSubWindows),
            ("Close All", self._workspace.clear_panels),
        ):
            action = QAction(text, self)
            action.triggered.connect(lambda _checked=False, fn=slot: fn())
            windows_menu.addAction(action)
            self._windows_actions.append(action)

        tools_menu = menu_bar.addMenu("&Tools")
        self._download_cra_action = QAction("Download CRA Edition…", self)
        self._download_cra_action.triggered.connect(self._on_download_cra_edition)
        tools_menu.addAction(self._download_cra_action)
        self._update_tax_config_action = QAction("Update Tax Configuration from Repo…", self)
        self._update_tax_config_action.triggered.connect(self._on_update_tax_config_from_repo)
        tools_menu.addAction(self._update_tax_config_action)
        self._import_tax_config_action = QAction("Import Tax Configuration File…", self)
        self._import_tax_config_action.triggered.connect(self._on_import_tax_config)
        tools_menu.addAction(self._import_tax_config_action)
        self._tax_editions_action = QAction("Tax &Editions…", self)
        self._tax_editions_action.triggered.connect(self._on_tax_editions)
        tools_menu.addAction(self._tax_editions_action)

        help_menu = menu_bar.addMenu("&Help")
        self._help_contents_action = QAction("Payette &Help", self)
        self._help_contents_action.setShortcut("F1")
        self._help_contents_action.triggered.connect(self._on_help_contents)
        help_menu.addAction(self._help_contents_action)
        help_menu.addSeparator()
        self._about_action = QAction("&About Payette", self)
        self._about_action.triggered.connect(self._on_about)
        help_menu.addAction(self._about_action)

        # Every action that reads or writes the database is disabled while locked.
        # The CRA download (writes to cra_data, not the DB) stays available.
        # The Help menu (About + offline Help) touches no data and is deliberately
        # excluded too, so it works even while the vault is locked.
        self._data_actions = [
            self._tax_editions_action,
            self._employer_action,
            self._employees_action,
            self._settings_action,
            self._new_pay_run_action,
            self._manual_import_action,
            self._import_csv_action,
            self._import_qb_action,
            self._manage_batches_action,
            self._remittances_action,
            self._rq_remittances_action,
            self._year_end_action,
            self._t4a_action,
            self._roe_action,
            # Importing/fetching a tax config registers the edition into the vault
            # DB, so (unlike the CRA download) it requires an unlocked database.
            self._update_tax_config_action,
            self._import_tax_config_action,
            *self._report_actions,
            *self._windows_actions,
        ]

    # --- Lock lifecycle ----------------------------------------------------
    def _update_lock_ui(self) -> None:
        """Reflect the current lock state in the menus, title, and status bar."""
        unlocked = self._session.is_unlocked()
        for action in self._data_actions:
            action.setEnabled(unlocked)
        self._close_db_action.setEnabled(unlocked)
        self._open_db_action.setEnabled(not unlocked)
        self._new_db_action.setEnabled(not unlocked)
        if unlocked:
            self.setWindowTitle(f"Payette — {self._session.vault_path.name}")
            self.statusBar().showMessage("Database open.")
        else:
            self.setWindowTitle("Payette — Locked")
            self.statusBar().showMessage("Database locked. Use File → Open Database to unlock.")

    def attempt_auto_open(self) -> None:
        """On launch, offer to reopen the last-used (or default) vault.

        Called once after the window is shown. If a remembered or default vault
        file exists, the unlock prompt for it appears automatically. If the
        operator cancels, the app stays locked and they can pick a different
        database via *File → Open*.
        """
        if self._session.is_unlocked():
            return
        target = self._auto_open_target()
        if target is None:
            _logger.info("auto_open_no_vault")
            return
        self._session.select_vault(target)
        self._unlock_selected_vault()

    def _auto_open_target(self) -> Path | None:
        """Return the vault to auto-open: last-used if present, else default."""
        last = self._last_vault_path()
        if last is not None and last.exists():
            return last
        return self._existing_default_vault()

    def _existing_default_vault(self) -> Path | None:
        """The default vault beside the exe, if one exists.

        Prefers the current ``payette.paydb``; falls back to a legacy
        ``payette.pdb`` in the same location (backward compat) so a
        vault created before the rename — or copied to a fresh machine — is still
        auto-detected. Returns ``None`` when no default vault exists yet.
        """
        default = self._session.default_vault_path
        if default.exists():
            return default
        for ext in LEGACY_VAULT_EXTS:
            legacy = default.with_suffix(ext)
            if legacy != default and legacy.exists():
                return legacy
        return None

    def _on_new_database(self) -> None:
        """Create a brand-new, empty protected database and set its password.

        Prompts for a location for the new portable ``.paydb`` (defaulting beside
        the executable), then shows the first-run setup dialog to choose a master
        password. On success the fresh, fully-migrated vault is created and left
        open. Refused while a database is already open — close it first.
        """
        if self._session.is_unlocked():
            QMessageBox.information(
                self,
                "New Database",
                "Close the current database first (File → Close Database) before "
                "creating a new one.",
            )
            return

        default = self._session.default_vault_path
        chosen, _selected_filter = QFileDialog.getSaveFileName(
            self,
            "Create New Payette Database",
            str(default),
            _VAULT_SAVE_FILTER,
            # Confirm any overwrite ourselves (below), so behaviour is identical
            # headless and native and we can securely remove the old file first.
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not chosen:
            self.statusBar().showMessage("New database cancelled.", 5000)
            return

        path = Path(chosen)
        # Default a new vault to ``.paydb``, but respect an explicitly-typed known
        # vault extension (e.g. a legacy ``.pdb``) rather than overriding it.
        if path.suffix.lower() not in KNOWN_VAULT_EXTS:
            path = path.with_suffix(VAULT_EXT)

        if path.exists():
            confirm = QMessageBox.question(
                self,
                "Replace Existing File?",
                f"“{path.name}” already exists. Replace it with a new, empty "
                "database?\n\nThis permanently deletes the existing file.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if confirm != QMessageBox.StandardButton.Yes:
                self.statusBar().showMessage("New database cancelled.", 5000)
                return
            try:
                path.unlink()
            except OSError as exc:
                _logger.error("new_database_replace_failed", error_type=type(exc).__name__)
                QMessageBox.warning(
                    self,
                    "New Database",
                    f"Could not replace “{path.name}”. It may be open in another program.",
                )
                return

        # Point the (locked) session at the new path and run first-run setup,
        # which calls VaultSession.create() to write the fresh vault.
        self._session.select_vault(path)
        dialog = SetupProtectionDialog(self._session, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.statusBar().showMessage("New database cancelled.", 5000)
            return
        self._finish_open(recovered=False)

    def _on_open_database(self) -> None:
        """Let the operator choose a vault file to open (or create the first one).

        Opens a file picker so a different, portable ``.paydb`` (or a legacy
        ``.pdb``) can be selected. Cancelling the picker when no vault exists yet
        offers first-run setup.
        """
        if self._session.is_unlocked():
            return
        start = self._auto_open_target() or self._session.default_vault_path
        chosen, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Open Payette Database",
            str(start.parent),
            _VAULT_OPEN_FILTER,
        )
        if chosen:
            self._session.select_vault(Path(chosen))
            self._unlock_selected_vault()
            return
        # Picker cancelled. With no vault file anywhere yet, offer to create one.
        # A *remembered* path whose file no longer exists (e.g. the vault was
        # deleted) must not block this — check the file, not just whether a path
        # was remembered, or first-run setup becomes unreachable.
        last = self._last_vault_path()
        no_existing_vault = self._existing_default_vault() is None and (
            last is None or not last.exists()
        )
        if no_existing_vault:
            self._offer_first_run()
        else:
            self.statusBar().showMessage("Open cancelled.", 5000)

    def _unlock_selected_vault(self) -> None:
        """Show the unlock (or first-run setup) dialog for the selected vault."""
        if self._session.vault_exists():
            dialog: QDialog = UnlockDialog(self._session, self)
        else:
            dialog = SetupProtectionDialog(self._session, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.statusBar().showMessage("Open cancelled.", 5000)
            return
        recovered = (
            isinstance(dialog, UnlockDialog)
            and dialog.outcome is not None
            and dialog.outcome.recovered
        )
        self._finish_open(recovered=recovered)

    def _offer_first_run(self) -> None:
        """Create the default (beside-the-exe) vault via the setup dialog."""
        self._session.select_vault(self._session.default_vault_path)
        dialog = SetupProtectionDialog(self._session, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.statusBar().showMessage("Open cancelled.", 5000)
            return
        self._finish_open(recovered=False)

    def _finish_open(self, *, recovered: bool) -> None:
        """Complete an unlock: seed settings, remember the vault, refresh the UI."""
        # Ensure the operator settings exist (this used to run at startup, before
        # the DB was gated behind the vault).
        seed_default_settings()
        self._remember_vault_path(self._session.vault_path)
        _logger.info("database_unlocked", recovered=recovered)
        self._update_lock_ui()
        self._arm_idle_timer()
        # Build the workspace: restore the remembered favourite layout, or open
        # the default panel set on first use. Panels read on construction, so this
        # runs only now that the database is unlocked.
        if not self._workspace.restore_layout():
            self._workspace.populate_default()
        if recovered:
            QMessageBox.warning(
                self,
                "Database Was Left Open",
                "The database was left open after the app previously closed "
                "unexpectedly. It has been reopened and your unsaved changes were "
                "recovered.",
            )
        # Reconcile CRA data present on disk (shared) with this vault's
        # registrations, offering to register anything unregistered.
        self._offer_unregistered_editions()

    def _last_vault_path(self) -> Path | None:
        """Return the remembered last-opened vault path, or ``None``."""
        raw = QSettings("Payette", "Payette").value(LAST_VAULT_SETTING, "")
        text = str(raw) if raw else ""
        return Path(text) if text else None

    def _remember_vault_path(self, path: Path) -> None:
        """Persist ``path`` as the last-opened vault for the next launch."""
        settings = QSettings("Payette", "Payette")
        settings.setValue(LAST_VAULT_SETTING, str(path))
        settings.sync()

    def _on_close_database(self) -> None:
        """Close (re-encrypt and lock) the vault from the menu."""
        if not self._session.is_unlocked():
            return
        if self._lock_database():
            self.statusBar().showMessage("Database closed and locked.", 5000)

    def _lock_database(self) -> bool:
        """Seal and lock the vault, reporting a save failure to the operator.

        Returns:
            ``True`` if the vault was sealed and locked, ``False`` if the save
            failed (the vault stays open and no data is lost).
        """
        self._idle_timer.stop()
        # Remember the layout, then clear the workspace so no vault data remains
        # visible once the database is locked. Both touch only the UI/QSettings —
        # never the database — so they are safe before the seal.
        self._workspace.save_layout()
        self._workspace.clear_panels()
        try:
            self._session.close()
        except VaultError as exc:
            _logger.error("database_close_failed", error_type=type(exc).__name__)
            QMessageBox.warning(self, "Could Not Save", str(exc))
            # The vault is still open — repopulate the workspace we just cleared.
            if not self._workspace.restore_layout():
                self._workspace.populate_default()
            self._arm_idle_timer()
            return False
        _logger.info("database_locked")
        self._update_lock_ui()
        return True

    # --- Idle auto-lock ----------------------------------------------------
    def _idle_lock_minutes(self) -> int:
        """Return the configured idle auto-lock timeout in minutes (0 = off)."""
        raw = QSettings("Payette", "Payette").value(IDLE_LOCK_SETTING, 0)
        try:
            return max(0, int(str(raw)))  # QSettings.value returns object.
        except (TypeError, ValueError):
            return 0

    def _arm_idle_timer(self) -> None:
        """(Re)start the idle timer if auto-lock is enabled and the vault is open."""
        self._idle_timer.stop()
        minutes = self._idle_lock_minutes()
        if minutes > 0 and self._session.is_unlocked():
            self._idle_timer.start(minutes * 60 * 1000)

    def _on_idle_timeout(self) -> None:
        """Lock the vault after the configured idle period elapses."""
        if not self._session.is_unlocked():
            return
        _logger.info("idle_auto_lock_triggered")
        if self._lock_database():
            self.statusBar().showMessage("Database locked after inactivity.", 5000)

    def event(self, event: QEvent) -> bool:  # Qt override — activity re-arms idle lock
        # Re-arm the idle timer on any window activity while unlocked. Cheap and
        # only meaningful when auto-lock is enabled (else the timer is not running).
        # QMainWindow's own constructor dispatches events before this instance's
        # ``__init__`` has assigned ``_idle_timer``, so tolerate its absence.
        timer = getattr(self, "_idle_timer", None)
        if timer is not None and timer.isActive() and event.type() in _ACTIVITY_EVENTS:
            self._arm_idle_timer()
        return super().event(event)

    def _retint_panel_menu_icons(self) -> None:
        """Re-tint the Windows-menu panel glyphs from the current theme.

        Connected to every data-change signal on the bus: a theme switch (via
        Settings) recolors the menu glyphs so they stay legible. Cache-cheap when
        the theme is unchanged. The workspace repaints its open panels through its
        own bus connection, so this touches only the menu, not panel content.
        """
        for panel_id, action in self._panel_menu_actions:
            action.setIcon(panel_icon(panel_id))

    def _on_manage_employer(self) -> None:
        """Open the employer profile dialog."""
        _logger.info("employer_dialog_opened")
        EmployerDialog(self).exec()
        get_event_bus().employer_changed.emit()

    def _on_manage_employees(self) -> None:
        """Open the employee list dialog."""
        _logger.info("employees_dialog_opened")
        EmployeeListDialog(self).exec()
        get_event_bus().employees_changed.emit()

    def _on_manage_settings(self) -> None:
        """Open the application settings dialog (incl. the Security tab)."""
        _logger.info("settings_dialog_opened")
        SettingsDialog(self, session=self._session).exec()
        # The idle auto-lock preference may have changed — re-apply it now.
        self._arm_idle_timer()
        # Settings (incl. a theme change) may affect every open panel and the menu
        # glyphs — announce it so the workspace and menu refresh.
        get_event_bus().settings_changed.emit()

    def _on_new_pay_run(self) -> None:
        """Open the native pay-run dialog (compute a draft, review, finalize)."""
        _logger.info("pay_run_dialog_opened")
        PayRunDialog(self).exec()
        get_event_bus().pay_run_finalized.emit()

    def _on_manual_import(self) -> None:
        """Open the manual imported-entry dialog."""
        _logger.info("manual_import_dialog_opened")
        ManualImportDialog(self).exec()
        get_event_bus().import_finalized.emit()

    def _on_import_csv(self) -> None:
        """Open the generic-CSV import dialog."""
        _logger.info("csv_import_dialog_opened")
        ImportFileDialog("csv", self).exec()
        get_event_bus().import_finalized.emit()

    def _on_import_quickbooks(self) -> None:
        """Open the QuickBooks-import dialog."""
        _logger.info("quickbooks_import_dialog_opened")
        ImportFileDialog("quickbooks", self).exec()
        get_event_bus().import_finalized.emit()

    def _on_manage_batches(self) -> None:
        """Open (or focus) the import-batch manager panel (list, complete, reverse)."""
        _logger.info("import_batches_panel_opened")
        self._workspace.open_panel("import_batches")

    def _on_view_remittances(self) -> None:
        """Open (or focus) the source-deduction remittance tracker panel."""
        _logger.info("remittance_view_opened")
        self._workspace.open_panel("remittances")

    def _on_view_rq_remittances(self) -> None:
        """Open (or focus) the Revenu Québec remittance tracker panel."""
        _logger.info("rq_remittance_view_opened")
        self._workspace.open_panel("rq_remittances")

    def _on_year_end(self) -> None:
        """Open (or focus) the year-end T4 slips / summary / XML panel."""
        _logger.info("year_end_view_opened")
        self._workspace.open_panel("yearend_t4")

    def _on_t4a(self) -> None:
        """Open (or focus) the year-end T4A slips / summary / XML panel."""
        _logger.info("t4a_view_opened")
        self._workspace.open_panel("t4a")

    def _on_record_of_employment(self) -> None:
        """Open (or focus) the Record of Employment (ROE) issuing panel."""
        _logger.info("roe_view_opened")
        self._workspace.open_panel("roe")

    def _on_tax_editions(self) -> None:
        """Open (or focus) the Tax Editions panel."""
        _logger.info("tax_editions_opened")
        self._workspace.open_panel("tax_editions")

    def _open_report(self, panel_id: str) -> None:
        """Open (or focus) a report panel and log its open event.

        The single handler shared by every entry in the Reports menu (driven by
        :data:`_REPORTS_MENU`): each report differs only by its panel id, so no
        per-report clone handler is needed. The reports are modeless MDI panels,
        so a second open focuses the existing one rather than spawning a
        duplicate.

        Args:
            panel_id: The report panel's ``PANEL_ID`` to open or focus.
        """
        _logger.info(f"{panel_id}_opened")
        self._workspace.open_panel(panel_id)

    def _on_help_contents(self) -> None:
        """Open the topic-based, offline Help window.

        Works whether the vault is locked or unlocked — it renders bundled local
        pages and touches no data.
        """
        _logger.info("help_window_opened")
        HelpWindow(self).exec()

    def _on_about(self) -> None:
        """Open the *About Payette* dialog (version, repo, and tax-site links)."""
        _logger.info("about_dialog_opened")
        AboutDialog(self).exec()

    def _on_download_cra_edition(self) -> None:
        """Handle the *Download CRA Edition* menu action.

        Opens :class:`~payette.ui.dialogs.EditionDownloadDialog` for the operator
        to choose among the editions whose residue ships with the app. If the
        chosen edition is already installed, the operator is asked before anything
        is replaced. Otherwise the fetch is dispatched onto a worker thread via
        :meth:`_start_edition_download` — the downloader never runs on the GUI
        thread.
        """
        _logger.info("cra_edition_download_requested")
        offers = bundled_edition_offers()
        if not offers:
            QMessageBox.information(
                self,
                _DOWNLOAD_DIALOG_TITLE,
                "No edition can be built from raw CRA data in this version. Use "
                "Tools → Update Tax Configuration from Repo… instead.",
            )
            return

        dialog = EditionDownloadDialog(editions=offers, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.statusBar().showMessage("CRA edition download cancelled.", 5000)
            return

        label = dialog.selected_label()
        effective_start = dialog.selected_effective_start()

        # Reconcile against what already exists. Three cases:
        #  * registered in this vault → offer to re-download and overwrite;
        #  * on disk but not registered here (downloaded under another vault) →
        #    offer to register the existing data, or re-download;
        #  * neither → the normal fresh download.
        # The registration/overwrite checks read and write the vault database, so
        # they only apply when it is unlocked; a locked download just fetches.
        unlocked = self._session.is_unlocked()
        registered = unlocked and get_edition(label) is not None
        on_disk = (get_settings().cra_data_dir / label).exists()

        if registered:
            if not self._confirm_edition_overwrite(label):
                self.statusBar().showMessage("CRA edition download cancelled.", 5000)
                return
            self._start_edition_download(label, effective_start, overwrite=True)
            return

        if on_disk and unlocked:
            choice = QMessageBox.question(
                self,
                _DOWNLOAD_DIALOG_TITLE,
                f"CRA edition {label} is already on disk (downloaded under another "
                f"vault) but is not registered in this vault.\n\nRegister the existing "
                f"data into this vault? Choose No to re-download and replace it.",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if choice == QMessageBox.StandardButton.Cancel:
                self.statusBar().showMessage("CRA edition download cancelled.", 5000)
                return
            if choice == QMessageBox.StandardButton.Yes:
                self._register_edition_from_disk(label)
                return
            self._start_edition_download(label, effective_start, overwrite=True)
            return

        self._start_edition_download(label, effective_start)

    def _confirm_edition_overwrite(self, label: str) -> bool:
        """Ask before overwriting an installed edition, warning if runs pin it.

        Args:
            label: The edition about to be re-downloaded/overwritten.

        Returns:
            ``True`` if the operator confirmed the overwrite.
        """
        pinned = finalized_run_count(label)
        warning = ""
        if pinned:
            warning = (
                f"\n\nWarning: {pinned} finalized pay run(s) use this edition. "
                f"Re-downloading may change already-filed figures."
            )
        response = QMessageBox.question(
            self,
            _DOWNLOAD_DIALOG_TITLE,
            f"CRA edition {label} is already installed. Re-download and overwrite it?{warning}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return response == QMessageBox.StandardButton.Yes

    def _register_edition_from_disk(self, label: str) -> None:
        """Register an already-on-disk edition into the current vault.

        Args:
            label: The edition label whose files are on disk.
        """
        try:
            register_from_disk(label, allow_replace=False)
        except TaxConfigAdminError as exc:
            QMessageBox.warning(
                self, _DOWNLOAD_DIALOG_TITLE, f"Could not register edition {label}:\n{exc}"
            )
            return
        _logger.info("cra_edition_registered_from_disk_ui", label=label)
        self.statusBar().showMessage(f"CRA edition {label} registered.", 5000)
        get_event_bus().tax_data_changed.emit()
        QMessageBox.information(
            self, _DOWNLOAD_DIALOG_TITLE, f"CRA edition {label} registered into this vault."
        )

    def _start_edition_download(
        self, label: str, effective_start: date, *, overwrite: bool = False
    ) -> None:
        """Dispatch a CRA edition download onto a QThreadPool worker.

        Runs :func:`payette.engine.downloader.download_edition` off the GUI
        thread via :class:`payette.ui.workers.Worker` so the window stays
        responsive during the fetch; progress and the final result are
        delivered back on the GUI thread through the worker's signals.

        Args:
            label: The effective-date label to download, e.g. ``"2026-01"``.
            effective_start: The date the edition takes effect.
            overwrite: When ``True``, replace an existing edition on disk and
                re-register it in place (the operator confirmed the overwrite).
        """
        self.statusBar().showMessage(f"Downloading CRA edition {label}…")
        worker = Worker(
            downloader.download_edition,
            label,
            effective_start,
            report_progress=True,
            # Inject a cancellation predicate so shutdown can stop the fetch
            # promptly between files instead of running all 21 to completion.
            report_cancel=True,
            overwrite=overwrite,
        )
        worker.signals.progress.connect(self._on_edition_download_progress)
        worker.signals.finished.connect(lambda _edition: self._on_edition_download_finished(label))
        worker.signals.error.connect(self._on_edition_download_error)
        # Keep a reference alive until a terminal signal fires — a QRunnable
        # started on QThreadPool is not otherwise referenced from Python.
        self._active_download_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_edition_download_progress(self, percent: int) -> None:
        """Update the status bar with the in-progress download percentage.

        Args:
            percent: The download's completion percentage (0-100).
        """
        self.statusBar().showMessage(f"Downloading CRA edition… {percent}%")

    def _on_edition_download_finished(self, label: str) -> None:
        """Report a successful CRA edition download to the operator.

        Args:
            label: The effective-date label that finished downloading.
        """
        self._active_download_worker = None
        _logger.info("cra_edition_download_succeeded", label=label)
        self.statusBar().showMessage(f"CRA edition {label} downloaded.", 5000)
        # Reflect the new edition in the dashboard's CRA-freshness tile.
        get_event_bus().tax_data_changed.emit()
        QMessageBox.information(
            self, _DOWNLOAD_DIALOG_TITLE, f"CRA edition {label} downloaded successfully."
        )

    def _on_edition_download_error(self, message: str) -> None:
        """Report a failed CRA edition download to the operator.

        Args:
            message: The human-readable error message from the worker's error
                signal (never contains secrets — the downloader logs and raises
                only non-sensitive diagnostic text).
        """
        self._active_download_worker = None
        _logger.error("cra_edition_download_failed", error=message)
        self.statusBar().clearMessage()
        QMessageBox.warning(
            self, _DOWNLOAD_DIALOG_TITLE, f"CRA edition download failed:\n{message}"
        )

    # --- Tax-config repo fetch ----------------------------------------------
    def _on_update_tax_config_from_repo(self) -> None:
        """Handle *Tools → Update Tax Configuration from Repo…*.

        Loads the signed catalogue of published editions (falling back to the
        installed editions when it cannot be loaded), then fetches the chosen
        per-year ``tax_config.json`` from the project repo, which
        is **verified against the public key bundled in the exe before it is
        trusted** — an unsigned or tampered download is refused and the
        existing tax data is left unchanged. The fetch runs off the GUI thread on a
        worker (mirroring the CRA-CSV download); registration requires an unlocked
        vault.
        """
        self.statusBar().showMessage("Loading the published edition list…")
        worker = Worker(_fetch_edition_index_or_refusal)
        worker.signals.finished.connect(self._on_edition_index_ready)
        worker.signals.error.connect(self._on_edition_index_error)
        self._active_fetch_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_edition_index_error(self, message: str) -> None:
        """Fall back to the installed editions when the catalogue is unavailable."""
        self._active_fetch_worker = None
        _logger.warning("edition_index_unavailable", error=message)
        known = {offer.label: offer for offer in bundled_edition_offers()}
        if self._session.is_unlocked():
            for e in list_editions():
                known[e.label] = EditionOffer(e.label, e.effective_start, "installed")
        installed = tuple(sorted(known.values(), key=lambda offer: offer.effective_start))
        if not installed:
            self.statusBar().clearMessage()
            QMessageBox.warning(
                self,
                _UPDATE_CONFIG_TITLE,
                f"The published edition list could not be loaded:\n{message}",
            )
            return
        QMessageBox.information(
            self,
            _UPDATE_CONFIG_TITLE,
            f"The published edition list could not be loaded:\n{message}\n\n"
            "Showing the editions already installed or known to this version.",
        )
        self._choose_repo_edition(installed)

    def _on_edition_index_ready(
        self, offers: tuple[EditionOffer, ...] | ConfigVerificationError
    ) -> None:
        """Offer the editions listed in the verified catalogue."""
        self._active_fetch_worker = None
        if isinstance(offers, ConfigVerificationError):
            # A catalogue that fails verification may be tampered with, so it gets no
            # fallback list: offering the installed editions would hide the refusal.
            _logger.error("edition_index_verification_failed", error=str(offers))
            self.statusBar().clearMessage()
            QMessageBox.critical(
                self,
                _UPDATE_CONFIG_TITLE,
                "The published edition list failed signature verification and was "
                f"refused:\n{offers}\n\nNo tax configuration was changed.",
            )
            return
        if not offers:
            self.statusBar().clearMessage()
            QMessageBox.information(
                self, _UPDATE_CONFIG_TITLE, "No tax-configuration editions are published yet."
            )
            return
        self._choose_repo_edition(offers)

    def _choose_repo_edition(self, offers: tuple[EditionOffer, ...]) -> None:
        """Let the operator pick one of ``offers`` and start its verified fetch."""
        self.statusBar().clearMessage()
        dialog = EditionDownloadDialog(
            editions=offers,
            parent=self,
            title="Update Tax Configuration",
            intro=(
                "Fetch a signed tax-configuration edition from the Payette repository.\n"
                "The download is signature-verified before it is trusted; an unsigned\n"
                "or tampered file is refused and your current data is left unchanged."
            ),
            accept_text="Fetch",
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.statusBar().showMessage("Tax-config update cancelled.", 5000)
            return

        label = dialog.selected_label()
        already = (
            get_settings().cra_data_dir / label / TAX_CONFIG_FILENAME
        ).is_file() or get_edition(label) is not None
        allow_replace = False
        if already:
            pinned = finalized_run_count(label)
            warning = ""
            if pinned:
                warning = (
                    f"\n\nWarning: {pinned} finalized pay run(s) use this edition. "
                    f"Replacing may change already-filed figures."
                )
            response = QMessageBox.question(
                self,
                _UPDATE_CONFIG_TITLE,
                f"Edition {label} already exists. Fetch and replace it?{warning}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if response != QMessageBox.StandardButton.Yes:
                self.statusBar().showMessage("Tax-config update cancelled.", 5000)
                return
            allow_replace = True

        self._start_config_fetch(label, allow_replace=allow_replace)

    def _start_config_fetch(self, label: str, *, allow_replace: bool) -> None:
        """Dispatch a repo tax-config fetch onto a QThreadPool worker.

        Args:
            label: The edition label to fetch (e.g. ``"2026-01"``).
            allow_replace: Whether to overwrite an already-installed edition.
        """
        _logger.info("tax_config_fetch_requested", label=label)
        self.statusBar().showMessage(f"Fetching tax configuration {label}…")
        worker = Worker(fetch_config_from_repo, label, allow_replace=allow_replace)
        worker.signals.finished.connect(self._on_config_fetch_finished)
        worker.signals.error.connect(self._on_config_fetch_error)
        self._active_fetch_worker = worker
        QThreadPool.globalInstance().start(worker)

    def _on_config_fetch_finished(self, result: ImportResult) -> None:
        """Report a successful (verified) repo tax-config fetch to the operator."""
        self._active_fetch_worker = None
        _logger.info(
            "tax_config_fetch_succeeded",
            label=result.label,
            problem_count=len(result.problems),
        )
        self.statusBar().showMessage(f"Tax configuration {result.label} updated.", 5000)
        get_event_bus().tax_data_changed.emit()
        message = f"Updated tax configuration for edition {result.label} (signature verified)."
        if result.problems:
            missing = "\n  • ".join(result.problems)
            message += (
                "\n\nWarning: this configuration is missing data that pay runs need. "
                "Runs that rely on the following will fail until it is added:\n"
                f"  • {missing}"
            )
            QMessageBox.warning(self, _UPDATE_CONFIG_TITLE, message)
        else:
            QMessageBox.information(self, _UPDATE_CONFIG_TITLE, message)

    def _on_config_fetch_error(self, message: str) -> None:
        """Report a failed or refused repo tax-config fetch to the operator."""
        self._active_fetch_worker = None
        _logger.error("tax_config_fetch_failed", error=message)
        self.statusBar().clearMessage()
        QMessageBox.warning(
            self, _UPDATE_CONFIG_TITLE, f"Tax-configuration update failed:\n{message}"
        )

    # --- Tax-config import / on-disk reconcile ------------------------------
    def _on_import_tax_config(self) -> None:
        """Handle *Tools → Import Tax Configuration File…*.

        Lets the operator load a consolidated ``tax_config.json`` (a downloaded
        or hand-edited edition config) and register it into the current vault.
        Validates the file first, prompts before overwriting an existing edition
        (warning if finalized runs pin it), and warns if the edition's CRA CSVs
        are not on disk (so it cannot yet be used to calculate a pay run).
        """
        path_str, _filter = QFileDialog.getOpenFileName(
            self,
            "Import Tax Configuration File",
            "",
            "Tax configuration (*.json);;All files (*)",
        )
        if not path_str:
            self.statusBar().showMessage("Tax-config import cancelled.", 5000)
            return
        src = Path(path_str)

        # Validate up front so we can read the label for the overwrite prompt.
        try:
            config = read_config_file(src)
        except ConfigImportError as exc:
            QMessageBox.warning(self, "Import Tax Configuration", str(exc))
            return

        label = config.label
        already = (
            get_settings().cra_data_dir / label / TAX_CONFIG_FILENAME
        ).is_file() or get_edition(label) is not None
        allow_replace = False
        if already:
            pinned = finalized_run_count(label)
            warning = ""
            if pinned:
                warning = (
                    f"\n\nWarning: {pinned} finalized pay run(s) use this edition. "
                    f"Overwriting may change already-filed figures."
                )
            response = QMessageBox.question(
                self,
                "Import Tax Configuration",
                f"Edition {label} already exists. Overwrite it with this file?{warning}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if response != QMessageBox.StandardButton.Yes:
                self.statusBar().showMessage("Tax-config import cancelled.", 5000)
                return
            allow_replace = True

        try:
            result = import_config_file(src, allow_replace=allow_replace)
        except (ConfigImportError, ConfigVerificationError) as exc:
            # ConfigVerificationError is the present-but-invalid-signature refusal
            # (a tamper signal): nothing was imported, so surface it loudly.
            QMessageBox.warning(self, "Import Tax Configuration", str(exc))
            return

        _logger.info(
            "tax_config_imported_ui",
            label=result.label,
            problem_count=len(result.problems),
            signature_status=result.signature_status,
        )
        self.statusBar().showMessage(f"Tax configuration {result.label} imported.", 5000)
        get_event_bus().tax_data_changed.emit()
        if result.signature_status == STATUS_VERIFIED:
            message = f"Imported tax configuration for edition {result.label} (signature verified)."
        else:
            message = (
                f"Imported tax configuration for edition {result.label}.\n\n"
                "This configuration is unofficial/unverified — it does not carry a "
                "valid project signature, and you are responsible for confirming "
                "its figures."
            )
        if result.problems:
            # The engine now runs from the config itself, so missing edition data
            # is what would break a pay run — warn and list exactly what is absent.
            missing = "\n  • ".join(result.problems)
            message += (
                "\n\nWarning: this configuration is missing data that pay runs need. "
                "Runs that rely on the following will fail until it is added:\n"
                f"  • {missing}"
            )
            QMessageBox.warning(self, "Import Tax Configuration", message)
        else:
            QMessageBox.information(self, "Import Tax Configuration", message)

    def _offer_unregistered_editions(self) -> None:
        """On unlock, offer to register CRA data found on disk but not in this vault.

        The CRA files live under the shared app-data root, so an edition
        downloaded while another vault was open is present on disk but has no
        registration row in the just-opened vault (the "data on disk but
        unregistered" case). Offer to register it so the app can use it. Never
        raises into the unlock path.
        """
        try:
            pending = unregistered_on_disk()
        except Exception as exc:
            _logger.warning("unregistered_edition_scan_failed", error=str(exc))
            return
        if not pending:
            return

        labels = ", ".join(e.label for e in pending)
        plural = "editions" if len(pending) > 1 else "edition"
        it = "them" if len(pending) > 1 else "it"
        response = QMessageBox.question(
            self,
            "CRA Data Found",
            f"CRA data for {plural} {labels} is on disk but not registered in this "
            f"vault. Register {it} now so it can be used?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if response != QMessageBox.StandardButton.Yes:
            return

        registered: list[str] = []
        for edition in pending:
            try:
                register_from_disk(edition.label, allow_replace=False)
                registered.append(edition.label)
            except TaxConfigAdminError as exc:
                _logger.warning(
                    "unregistered_edition_register_failed", label=edition.label, error=str(exc)
                )
        if registered:
            _logger.info("unregistered_editions_registered", labels=registered)
            get_event_bus().tax_data_changed.emit()
            self.statusBar().showMessage(
                f"Registered CRA edition(s): {', '.join(registered)}.", 5000
            )

    def _cancel_active_worker(self) -> None:
        """Ask any in-flight download worker to stop at its next checkpoint.

        Idempotent and cheap: sets the worker's cancel flag so a subsequent
        pool join (see :meth:`shutdown`) returns promptly instead of blocking on
        a full CRA download. Safe to call from the GUI thread while the worker
        runs on a pool thread.
        """
        worker = self._active_download_worker
        if worker is not None:
            _logger.info("shutdown_cancelling_download_worker")
            worker.cancel()

    def shutdown(self) -> None:
        """Cancel in-flight workers and drain the global thread pool.

        Wired to :attr:`QApplication.aboutToQuit` in :func:`payette.app.main`, so
        it runs **after** :meth:`closeEvent` has already sealed the vault and
        wiped the working copy (that ordering is preserved — this touches
        only threads, never the vault). Requests cancellation of any active
        worker, drops queued-but-unstarted runnables, then joins the pool with a
        bounded wait so no native pool thread keeps the (onefile child) process
        alive. The process's deterministic final exit is guaranteed in
        :func:`payette.app.main`'s entry block.
        """
        _logger.info("shutdown_started")
        self._idle_timer.stop()
        self._cancel_active_worker()
        pool = QThreadPool.globalInstance()
        # Drop runnables still queued (never started), then join those running.
        pool.clear()
        if not pool.waitForDone(_SHUTDOWN_WORKER_WAIT_MS):
            # A fetch mid-request (httpx has its own timeout) may not observe the
            # cancel flag in time. The hard os._exit in app.main guarantees the
            # process still terminates; log so this is visible if it recurs.
            _logger.warning("shutdown_pool_wait_timed_out", timeout_ms=_SHUTDOWN_WORKER_WAIT_MS)
        _logger.info("shutdown_complete")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt override name
        """Seal and lock the vault (if open) **first**, then request cancel.

        On exit the database is always sealed before anything else: its data is
        re-encrypted and the plaintext working file wiped while the app is still
        fully alive. Only after that is any in-flight worker asked to cancel, so
        the vault seal never races thread teardown. If the
        save fails, the working file is preserved (recovered on the next open),
        the operator is told, and the window still closes — quitting never wipes
        unsaved data. The actual pool drain/join happens in :meth:`shutdown`,
        wired to ``aboutToQuit`` (fired after this returns), keeping the seal
        strictly before the thread teardown.

        Args:
            event: The Qt close event, accepted to allow the window to close.
        """
        _logger.info("main_window_closing")
        self._idle_timer.stop()
        # Remember the workspace layout on exit (panels are still open here) so the
        # favourite layout is restored on the next unlock. QSettings only — safe
        # before the seal and regardless of lock state.
        if self._session.is_unlocked():
            self._workspace.save_layout()
        # 1. Auto-lock the database first, before any thread teardown.
        if self._session.is_unlocked():
            try:
                self._session.close()
            except VaultError as exc:
                _logger.error("close_on_exit_save_failed", error_type=type(exc).__name__)
                QMessageBox.warning(
                    self,
                    "Could Not Save",
                    f"{exc}\n\nYour data is preserved and will be recovered the next "
                    "time you open the database.",
                )
        # 2. Now (vault already sealed) request cancellation of any in-flight
        #    worker so the aboutToQuit join in shutdown() returns promptly.
        self._cancel_active_worker()
        event.accept()


# Qt event types that count as user activity for the idle-lock timer.
_ACTIVITY_EVENTS = frozenset(
    {
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseMove,
        QEvent.Type.KeyPress,
        QEvent.Type.Wheel,
    }
)
