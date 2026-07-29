# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Application entry point for Payette.

Builds the PySide6 :class:`~PySide6.QtWidgets.QApplication`, initialises the
application-data directory tree and logging, then shows the main window with the
database **locked**.

The operator's data lives in an encrypted vault
(``payette.paydb``, alongside the executable). The app launches locked: no database
is opened at startup — the operator uses *File → Open Database…* to unlock it (or,
on first run, to set up protection). Vault *gating* is enabled here so any attempt
to reach the database before it is unlocked fails loudly rather than silently
creating an empty plaintext database.

Importing this module never touches a display: the
:class:`~PySide6.QtWidgets.QApplication` is constructed only inside :func:`main`,
so headless imports (and ``python -c "from payette.app import main"``) succeed
without a Qt platform plugin.
"""

from __future__ import annotations

import multiprocessing
import os
import sys
from types import TracebackType

from PySide6.QtWidgets import QApplication

from payette.config import get_settings
from payette.db import gate
from payette.logging import configure_logging, get_logger
from payette.paths import ensure_app_dirs
from payette.security import VaultSession
from payette.ui.main_window import MainWindow
from payette.ui.theme import apply_saved_theme


def _build_application() -> QApplication:
    """Return the process ``QApplication``, reusing an existing one if present.

    Constructing a second :class:`~PySide6.QtWidgets.QApplication` in a process
    raises, so an already-running instance (e.g. one created by a test harness)
    is reused rather than recreated.

    Returns:
        The active :class:`~PySide6.QtWidgets.QApplication`.
    """
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    app = QApplication(sys.argv)
    app.setApplicationName("Payette")
    app.setOrganizationName("Payette")
    # Default window/taskbar/alt-tab icon — the full-color brand mark,
    # replacing the generic Qt logo. Applied here so every window inherits it.
    from payette.ui.icons import app_icon

    app.setWindowIcon(app_icon())
    return app


def _install_excepthook() -> None:
    """Route uncaught exceptions through the redacting logger, not to stderr.

    An unhandled traceback could carry decrypted PII or (in the vault paths) key
    material. The structured logger already runs the PII-redaction processor over
    rendered tracebacks, so logging the exception there scrubs sensitive values;
    the raw traceback is never printed. :class:`KeyboardInterrupt` is left to the
    default handler.

    Redaction assumption: CPython's default traceback rendering does not include
    local/argument *values*, so a password or key held in a frame never appears in
    the rendered string (only SIN-shaped runs and known sensitive keys are masked).
    If a richer traceback formatter that captures locals is ever enabled, that
    assumption breaks and the redaction would need to cover frame locals too.
    """
    logger = get_logger("payette.app")

    def _hook(
        exc_type: type[BaseException],
        exc: BaseException,
        tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logger.error("unhandled_exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook


def _flush_std_streams() -> None:
    """Flush stdout/stderr if present, tolerating the windowed build's ``None``.

    A ``console=False`` PyInstaller build leaves ``sys.stdout`` and
    ``sys.stderr`` as ``None`` (there is no console attached), so a bare
    ``sys.stdout.flush()`` would raise ``AttributeError``. Called just before the
    hard :func:`os._exit` in the entry block, where an unhandled exception would
    surface PyInstaller's error dialog and keep the process alive — precisely the
    leak this flush avoids.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()


def main() -> int:
    """Start Payette: initialise state, show the (locked) main window, run the loop.

    Performs first-run setup in order — create the app-data tree, configure
    logging, enable vault gating — then constructs the Qt application and shows the
    main window with the database locked. The database is opened only when the
    operator unlocks the vault from the File menu.

    Returns:
        The Qt event loop's exit code, suitable for ``raise SystemExit(...)``.
    """
    settings = get_settings()
    paths = ensure_app_dirs()
    configure_logging(settings.log_file, settings.log_level)
    _install_excepthook()
    logger = get_logger("payette.app")
    logger.info("app_starting", data_dir=str(settings.data_dir))

    # Engage the vault gate: until the operator unlocks, default database
    # connections raise instead of silently creating an empty plaintext DB.
    gate.enable()

    app = _build_application()
    # Apply the persisted color theme before any window is built, so
    # the lock/unlock screen and the whole app render themed from the first frame.
    # The theme lives in QSettings (not the vault-gated app_settings), so it is
    # readable here while the database is still locked.
    apply_saved_theme(app)
    session = VaultSession(paths)
    window = MainWindow(session)
    # Drain background workers and the thread pool on quit — after closeEvent has
    # sealed the vault — so no native pool thread keeps the (onefile child)
    # process alive and locking dist/payette.exe.
    app.aboutToQuit.connect(window.shutdown)
    # Start maximized so the MDI workspace has room for panels.
    window.showMaximized()
    logger.info("app_started", vault_exists=session.vault_exists())

    # Offer to reopen the last-used (or default) vault automatically. Cancelling
    # leaves the app locked; the operator can pick a different database from the
    # File menu.
    window.attempt_auto_open()

    exit_code = app.exec()
    logger.info("app_stopped", exit_code=exit_code)
    return exit_code


if __name__ == "__main__":
    # freeze_support() must be the first call in a frozen app's entry point.
    # Payette does not use multiprocessing, so this is a defensive no-op here —
    # ruled out as the cause of leftover processes, but kept as the
    # canonical guard in case a future dependency spawns a child process.
    multiprocessing.freeze_support()
    _exit_code = main()
    # Deterministic exit. Cleanup has already run via aboutToQuit
    # (vault sealed in closeEvent, pool drained in MainWindow.shutdown). os._exit
    # then terminates the interpreter immediately so no lingering native Qt pool
    # thread can keep the PyInstaller onefile child alive and lock
    # dist/payette.exe. Flush first because os._exit skips buffer flushing and
    # atexit handlers; the rotating-file logger writes each record synchronously,
    # so no log data is lost. _flush_std_streams tolerates the windowed build's
    # None stdout/stderr so the flush never raises here.
    _flush_std_streams()
    os._exit(_exit_code)
