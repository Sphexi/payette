# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Application data-directory resolution for Payette.

Payette is a native Windows desktop app; all of its state lives under a single
per-user application-data root, ``%APPDATA%\\Payette`` (the Windows *roaming*
profile location). This module resolves that root and the fixed set of paths
beneath it, and creates the directory tree on first run.

Resolved layout
---------------
======================  ============================================
Item                    Path
======================  ============================================
Application root        ``%APPDATA%\\Payette``
Encrypted vault         ``<exe dir>\\payette.paydb`` (alongside the exe)
Working database        ``%LOCALAPPDATA%\\Payette\\open\\payette.db`` (transient)
SQLite database         ``<root>\\payette.db`` (default/legacy; resolver fallback)
CRA rate data           ``<root>\\cra_data\\<edition>\\`` (gitignored)
Logs                    ``<root>\\logs\\payette.log`` (rotating)
Settings bootstrap      ``<root>\\settings`` (non-sensitive)
======================  ============================================

The operator's live data is held in the **encrypted vault**
(``payette.paydb``, always ciphertext, kept beside ``payette.exe`` so it is easy to
find and can travel between machines / a cloud folder). While the vault is
unlocked, a decrypted **working** copy lives under the local (non-synced)
``%LOCALAPPDATA%\\Payette\\open`` directory; it is wiped on close. The legacy
``<root>\\payette.db`` remains only as the resolver fallback for the test suite
and un-gated code paths.

Dev / test override
-------------------
Setting the ``PAYETTE_DATA_DIR`` environment variable overrides the application
root, so tests and CI point Payette at a throwaway temporary directory instead
of the operator's real ``%APPDATA%``. This is a development convenience
only; the packaged ``.exe`` relies on ``%APPDATA%\\Payette``.

On non-Windows hosts (developer machines and CI runners), ``%APPDATA%`` is
usually unset. When neither ``PAYETTE_DATA_DIR`` nor ``APPDATA`` is available the
root falls back to a platform-appropriate per-user data directory so the app and
its tests still function; production remains Windows-only.

This module is pure standard library — no third-party imports — so it can be
imported before anything else (logging, config, database) during startup.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# Environment variable that overrides the application-data root (dev/test only).
_DATA_DIR_ENV = "PAYETTE_DATA_DIR"

# The Windows roaming application-data environment variable.
_APPDATA_ENV = "APPDATA"

# The Windows *local* (non-roaming) application-data environment variable. Used
# for the transient decrypted working database: it must NOT live in
# a folder that a cloud service might sync, so it goes under LOCALAPPDATA rather
# than the roaming APPDATA root or the vault's folder.
_LOCALAPPDATA_ENV = "LOCALAPPDATA"

# The application's directory name within the roaming application-data location.
_APP_DIR_NAME = "Payette"

# Dev/test overrides for the vault and working locations. In a packaged
# build the vault sits next to ``payette.exe`` and the working copy under
# ``%LOCALAPPDATA%``; these overrides let the test suite redirect both into an
# isolated directory. They default (below) to sit under the app-data root so an
# un-frozen developer run is self-contained without setting anything.
_VAULT_PATH_ENV = "PAYETTE_VAULT_PATH"
_WORKING_DIR_ENV = "PAYETTE_WORKING_DIR"

# The encrypted at-rest vault's file extension (renamed from ".pdb" to avoid a
# naming collision). ".paydb" = **pay**ette **d**ata**b**ase — chosen over ".pdb"
# so the operator's data file no longer collides with the Visual Studio "Program
# Database" / Python-debugger association (which showed the vault with a build-tool
# icon). The extension is purely cosmetic: the vault is whole-file AES-256-GCM-SIV
# with its own header (``security/vault.py``) and nothing in the format keys off
# the filename or suffix, so legacy ``payette.pdb`` vaults still open unchanged.
VAULT_EXT = ".paydb"

# Vault extensions still accepted when opening (portability / backward compat): a
# vault created before the rename, or carried from an older install, keeps working.
LEGACY_VAULT_EXTS: tuple[str, ...] = (".pdb",)

# Every extension recognised as a Payette vault (current + legacy). Used for the
# Open file-filter and to avoid re-suffixing a vault the operator explicitly named.
KNOWN_VAULT_EXTS: tuple[str, ...] = (VAULT_EXT, *LEGACY_VAULT_EXTS)

# The default vault filename beside the executable. The only Payette data file that
# lives alongside the exe, by operator request (portable, easy to find,
# cloud-hostable). Always ciphertext at rest; the plaintext SQLite database only
# ever exists in the working directory while the vault is unlocked.
_VAULT_FILENAME = f"payette{VAULT_EXT}"

# The decrypted SQLite working file's name and its parent directory name under the
# local (non-synced) application-data location.
_WORKING_DIR_NAME = "open"
_WORKING_DB_FILENAME = "payette.db"


@dataclass(frozen=True, slots=True)
class AppPaths:
    """The resolved set of application-data paths for a running Payette instance.

    All paths are absolute and derived from a single application ``root``. The
    dataclass is frozen because the resolved layout is fixed for a process; call
    :func:`get_paths` to resolve it and :func:`ensure_app_dirs` to create the
    directory tree.

    Attributes:
        root: The application-data root (``%APPDATA%\\Payette`` or an override).
        db_path: The default SQLite database file (``<root>\\payette.db``). The
            operator's live database is the decrypted
            :attr:`working_db_path`; ``db_path`` remains the resolver fallback for
            code paths (and tests) that open a database by the default location.
        cra_data_dir: Root directory for edition-versioned CRA data
            (``<root>\\cra_data``); each edition lives in a ``<label>`` subdir.
        logs_dir: Directory holding the rotating log file (``<root>\\logs``).
        log_file: The rotating structured-log file (``<logs_dir>\\payette.log``).
        settings_path: The non-sensitive settings bootstrap file
            (``<root>\\settings``).
        vault_path: The encrypted at-rest database vault. In a
            packaged build this sits **alongside** ``payette.exe`` (portable,
            cloud-hostable); in a dev/test run it defaults under :attr:`root`.
            Always ciphertext on disk.
        working_dir: The local, **non-synced** directory holding the decrypted
            working database while the vault is unlocked
            (``%LOCALAPPDATA%\\Payette\\open`` in a packaged build). Kept out of
            the vault's folder so a cloud-synced vault never syncs plaintext.
        working_db_path: The decrypted SQLite working file
            (``<working_dir>\\payette.db``) — the live database between Open and
            Close. Wiped on Close/exit.
    """

    root: Path
    db_path: Path
    cra_data_dir: Path
    logs_dir: Path
    log_file: Path
    settings_path: Path
    vault_path: Path
    working_dir: Path
    working_db_path: Path

    @property
    def directories(self) -> tuple[Path, ...]:
        """Return every directory that must exist for the app to run.

        Returns:
            The application directories to create on first run, in a stable
            order (the root first). Excludes file paths such as
            :attr:`db_path`, :attr:`log_file`, and :attr:`settings_path`. The
            :attr:`vault_path`'s parent is included so the alongside-the-exe
            (or override) folder exists before the first vault is written, and
            :attr:`working_dir` so the decrypted working copy has a home.
        """
        return (
            self.root,
            self.cra_data_dir,
            self.logs_dir,
            self.vault_path.parent,
            self.working_dir,
        )


def _resolve_root() -> Path:
    """Resolve the application-data root directory.

    Resolution order:

    1. ``PAYETTE_DATA_DIR`` if set (dev/test override) — used verbatim as the
       root, without appending the app-dir name.
    2. ``%APPDATA%\\Payette`` on Windows (the shipped mechanism).
    3. A platform-appropriate per-user data directory as a last-resort fallback
       for non-Windows developer/CI hosts where ``APPDATA`` is unset.

    Returns:
        The absolute application-data root directory (not yet created).
    """
    override = os.environ.get(_DATA_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()

    appdata = os.environ.get(_APPDATA_ENV)
    if appdata:
        return (Path(appdata) / _APP_DIR_NAME).resolve()

    # Non-Windows fallback (developer machines / CI): mirror the XDG data-home
    # convention so tests and local runs work without %APPDATA%.
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data_home) if xdg_data_home else Path.home() / ".local" / "share"
    return (base / _APP_DIR_NAME).resolve()


def _executable_dir() -> Path | None:
    """Return the directory containing the packaged executable, or ``None``.

    In a PyInstaller build, :data:`sys.frozen` is set and :data:`sys.executable`
    is ``payette.exe`` itself, so its parent is the folder the operator sees. In a
    normal (un-frozen) interpreter run there is no packaged executable — the
    caller falls back to the app-data root instead.

    Returns:
        The absolute directory of the packaged ``payette.exe`` when frozen,
        otherwise ``None``.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return None


def bundled_assets_dir() -> Path:
    """Return the directory holding Payette's read-only bundled assets.

    These are the assets vendored under ``src/payette/assets`` (help pages,
    fonts, icons) that ship *inside* the application — as opposed to the writable
    application-data tree resolved by :func:`get_paths`.

    Resolution:

    1. In a PyInstaller build, ``datas`` are unpacked at runtime under
       :data:`sys._MEIPASS`. ``payette.spec`` maps ``src/payette/assets`` to
       ``payette/assets``, so the assets live at
       ``<_MEIPASS>\\payette\\assets``.
    2. In a normal (un-frozen) interpreter run they live beside this module, at
       ``<package dir>\\assets`` (i.e. ``src/payette/assets``).

    Returns:
        The absolute directory containing the bundled assets. The path is not
        guaranteed to exist (callers should handle a missing asset gracefully).
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass is not None:
        return (Path(meipass) / "payette" / "assets").resolve()
    return (Path(__file__).resolve().parent / "assets").resolve()


def help_assets_dir() -> Path:
    """Return the directory holding the bundled offline Help pages.

    The topic-based Help window renders these local HTML pages via a
    ``QTextBrowser`` — no network fetch, no embedded web engine.

    Returns:
        ``<bundled assets>\\help`` — the folder of vendored help pages.
    """
    return bundled_assets_dir() / "help"


def form_templates_dir() -> Path:
    """Return the operator's fillable-form-templates directory.

    The default location Payette looks for the operator-supplied official
    fillable government forms (CRA T4 / T4 Summary, Revenu Québec RL-1) that the
    fill renderer imposes computed values on. These Crown-copyright blanks are
    **operator-supplied** — never bundled or committed — so this writable folder
    under the application-data root is where the operator drops them. The path is
    overridable in app settings (:mod:`payette.output.form_templates`).

    Returns:
        ``<root>\\form_templates`` — not guaranteed to exist (the resolver treats
        a missing folder as "no template" and falls back to the facsimile).
    """
    return get_paths().root / "form_templates"


def bundled_form_templates_dir() -> Path:
    """Return the optional bundled fillable-form-templates directory.

    A private-build-only location (``<bundled assets>\\form_templates``) that is
    **empty in the public repository and gitignored**. An operator who has decided
    the Crown-copyright reproduction terms cover their use may drop the blank
    forms here at their own build time to make ``payette.exe`` self-contained; the
    resolver searches it after the operator's writable folder.

    Returns:
        ``<bundled assets>\\form_templates`` — not guaranteed to exist.
    """
    return bundled_assets_dir() / "form_templates"


def _resolve_vault_path(root: Path) -> Path:
    """Resolve the encrypted vault file path.

    Resolution order:

    1. ``PAYETTE_VAULT_PATH`` if set (dev/test override) — used verbatim as the
       full path to the vault file.
    2. When ``PAYETTE_DATA_DIR`` is overriding the root (the test/dev sandbox),
       keep the vault inside it (``<root>\\payette.paydb``) so a test never writes a
       vault into the operator's real exe folder.
    3. Alongside ``payette.exe`` in a packaged build (``<exe dir>\\payette.paydb``)
       — the shipped behaviour: portable and easy to find.
    4. Under ``root`` (``<root>\\payette.paydb``) as the un-frozen dev fallback.

    Args:
        root: The resolved application-data root, used for the dev fallback.

    Returns:
        The absolute path to the vault file (not yet created).
    """
    override = os.environ.get(_VAULT_PATH_ENV)
    if override:
        return Path(override).expanduser().resolve()

    if not os.environ.get(_DATA_DIR_ENV):
        exe_dir = _executable_dir()
        if exe_dir is not None:
            return exe_dir / _VAULT_FILENAME

    return root / _VAULT_FILENAME


def _resolve_working_dir(root: Path) -> Path:
    """Resolve the local, non-synced working directory.

    Resolution order:

    1. ``PAYETTE_WORKING_DIR`` if set (dev/test override) — used verbatim.
    2. When ``PAYETTE_DATA_DIR`` is overriding the root (the test/dev sandbox),
       keep the working copy inside it (``<root>\\open``) so a test never writes a
       decrypted database into the operator's real ``%LOCALAPPDATA%``.
    3. ``%LOCALAPPDATA%\\Payette\\open`` on Windows — a per-user, **non-roaming**
       (and so non-cloud-synced) location for the decrypted working database.
    4. ``<root>\\open`` as the fallback where ``LOCALAPPDATA`` is unset
       (non-Windows developer/CI hosts).

    Args:
        root: The resolved application-data root, used for the fallback.

    Returns:
        The absolute working directory (not yet created).
    """
    override = os.environ.get(_WORKING_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()

    if not os.environ.get(_DATA_DIR_ENV):
        localappdata = os.environ.get(_LOCALAPPDATA_ENV)
        if localappdata:
            return (Path(localappdata) / _APP_DIR_NAME / _WORKING_DIR_NAME).resolve()

    return root / _WORKING_DIR_NAME


def get_paths() -> AppPaths:
    """Resolve the application-data layout for this process.

    Does not touch the filesystem; call :func:`ensure_app_dirs` to create the
    directory tree. Resolution honours the ``PAYETTE_DATA_DIR`` override so tests
    can redirect all state to a temporary directory.

    Returns:
        The fully-resolved :class:`AppPaths` for the current environment.
    """
    root = _resolve_root()
    logs_dir = root / "logs"
    working_dir = _resolve_working_dir(root)
    return AppPaths(
        root=root,
        db_path=root / "payette.db",
        cra_data_dir=root / "cra_data",
        logs_dir=logs_dir,
        log_file=logs_dir / "payette.log",
        settings_path=root / "settings",
        vault_path=_resolve_vault_path(root),
        working_dir=working_dir,
        working_db_path=working_dir / _WORKING_DB_FILENAME,
    )


def ensure_app_dirs(paths: AppPaths | None = None) -> AppPaths:
    """Create the application directory tree, returning the resolved paths.

    Idempotent: existing directories are left untouched. Safe to call on every
    startup before logging and the database are initialised.

    Args:
        paths: A pre-resolved :class:`AppPaths`. When omitted, :func:`get_paths`
            resolves the layout from the current environment.

    Returns:
        The :class:`AppPaths` whose directories now exist on disk.
    """
    resolved = paths if paths is not None else get_paths()
    for directory in resolved.directories:
        directory.mkdir(parents=True, exist_ok=True)
    return resolved
