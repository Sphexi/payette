"""Shared pytest fixtures and configuration for the Payette test suite.

Fully synchronous — no ``async def``, no asyncio, no aiosqlite. Every test is
isolated from the operator's real ``%APPDATA%\\Payette``:
the :func:`_isolated_data_dir` autouse fixture points ``PAYETTE_DATA_DIR`` at a
throwaway ``tmp_path`` subdirectory and clears the cached
:func:`payette.config.get_settings` singleton before and after each test.

GUI tests run headless. ``QT_QPA_PLATFORM`` is set to ``offscreen`` here (if not
already set by the environment) before any test can construct a
``QApplication``, so the pytest-qt suite (``tests/test_ui.py``) passes without
requiring the caller to export it manually — CI runs the GUI tests headless via
``QT_QPA_PLATFORM=offscreen``.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings

from payette.config import get_settings
from payette.db import init_db
from payette.paths import AppPaths, ensure_app_dirs, get_paths

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Create vaults at the OWASP-floor Argon2id cost during tests so the suite is not
# dominated by key-derivation time (production always uses the full committed
# cost). See ``payette.security.keys.KdfParams.default``.
os.environ.setdefault("PAYETTE_KDF_TEST_FAST", "1")

# Redirect QSettings (idle-lock preference, last-opened vault path) to a throwaway
# INI file so tests never read or write the operator's real machine settings
# (the Windows registry) — that would both pollute their app and leak between
# tests. Set before any QApplication is created. (Importing QtCore does not load a
# platform plugin, so this is safe above the QT_QPA_PLATFORM default.)
_QSETTINGS_DIR = tempfile.mkdtemp(prefix="payette_qsettings_")
QSettings.setDefaultFormat(QSettings.Format.IniFormat)
QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, _QSETTINGS_DIR)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Redirect every test's application-data root to a throwaway directory.

    Sets ``PAYETTE_DATA_DIR`` (the dev/test override honoured by
    :func:`payette.paths.get_paths`) to ``<tmp_path>/app_data`` and clears the
    cached :func:`payette.config.get_settings` singleton so the override always
    takes effect immediately, and never leaks into the next test.

    Yields:
        The isolated application-data root (not yet created on disk).
    """
    data_dir = tmp_path / "app_data"
    monkeypatch.setenv("PAYETTE_DATA_DIR", str(data_dir))
    monkeypatch.delenv("PAYETTE_LOG_LEVEL", raising=False)
    get_settings.cache_clear()
    # Start each test with a clean QSettings store (isolated to the temp INI set
    # up above) so the remembered vault path / idle-lock never leak between tests.
    store = QSettings("Payette", "Payette")
    store.clear()
    store.sync()
    yield data_dir
    get_settings.cache_clear()


@pytest.fixture
def app_paths() -> AppPaths:
    """The resolved :class:`AppPaths` for the isolated test data dir.

    Resolution only — the directory tree is not created; use
    :func:`ensure_app_dirs` or the :func:`initialized_db` fixture for that.
    """
    return get_paths()


@pytest.fixture
def initialized_db(app_paths: AppPaths) -> Path:
    """A fully migrated SQLite database under the isolated test data dir.

    Creates the application directory tree and runs :func:`payette.db.init_db`
    against the resolved ``db_path``.

    Returns:
        The path to the migrated database file.
    """
    ensure_app_dirs(app_paths)
    init_db(app_paths.db_path)
    return app_paths.db_path
