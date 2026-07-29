# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Desktop application configuration for Payette.

Payette is a native desktop app, **not** an environment-driven service: its
primary configuration is the fixed ``%APPDATA%\\Payette`` layout resolved by
:mod:`payette.paths`, and operator *payroll* preferences live in the
``app_settings`` database table, not here. This module exposes that layout
as a small, typed, validated settings object plus the two development-only
environment overrides described below.

Development / test overrides
---------------------------
* ``PAYETTE_DATA_DIR`` — relocate the entire application-data root (handled in
  :mod:`payette.paths`; tests point it at a temporary directory).
* ``PAYETTE_LOG_LEVEL`` — logging level name, default ``INFO``.

There are **no secrets in this configuration** — the app holds no API keys or
tokens here. The app does handle a **master password** and
derived encryption keys for the at-rest database vault, but those live only in
memory or inside the vault header (``payette.paydb``) — never in this settings
object, a config file, or the logs. See :mod:`payette.security`.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from payette.paths import AppPaths, get_paths

# Environment variable that overrides the logging level (dev/test only).
_LOG_LEVEL_ENV = "PAYETTE_LOG_LEVEL"

# Fallback logging level when ``PAYETTE_LOG_LEVEL`` is unset.
_DEFAULT_LOG_LEVEL = "INFO"


class Settings(BaseModel):
    """Typed, validated runtime settings derived from the app-data layout.

    Built by :func:`get_settings` from :func:`payette.paths.get_paths` plus the
    ``PAYETTE_LOG_LEVEL`` override. The model is frozen because the resolved
    configuration is fixed for the lifetime of a process.

    Attributes:
        data_dir: The application-data root (``%APPDATA%\\Payette`` or override).
        db_path: Filesystem path to the SQLite database file.
        cra_data_dir: Directory holding downloaded, edition-versioned CRA data.
        logs_dir: Directory holding the rotating log file.
        log_file: The rotating structured-log file path.
        settings_path: The non-sensitive settings bootstrap file path.
        log_level: Logging level name (e.g. ``"INFO"``, ``"DEBUG"``), sourced
            from ``PAYETTE_LOG_LEVEL`` and defaulting to ``"INFO"``.
    """

    model_config = ConfigDict(frozen=True)

    data_dir: Path
    db_path: Path
    cra_data_dir: Path
    logs_dir: Path
    log_file: Path
    settings_path: Path
    log_level: str = Field(default=_DEFAULT_LOG_LEVEL)

    @classmethod
    def from_paths(cls, paths: AppPaths, *, log_level: str) -> Settings:
        """Build a :class:`Settings` from a resolved :class:`AppPaths`.

        Args:
            paths: The resolved application-data layout.
            log_level: The logging level name to record.

        Returns:
            The corresponding frozen :class:`Settings` instance.
        """
        return cls(
            data_dir=paths.root,
            db_path=paths.db_path,
            cra_data_dir=paths.cra_data_dir,
            logs_dir=paths.logs_dir,
            log_file=paths.log_file,
            settings_path=paths.settings_path,
            log_level=log_level,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` instance.

    Resolves the application-data layout (:func:`payette.paths.get_paths`) and
    the ``PAYETTE_LOG_LEVEL`` override once and caches the result, so path
    resolution and environment parsing happen a single time per process.

    Tests that change ``PAYETTE_DATA_DIR`` or ``PAYETTE_LOG_LEVEL`` between cases
    must call ``get_settings.cache_clear()`` to force a re-read.

    Returns:
        The cached, validated :class:`Settings` instance.
    """
    log_level = os.environ.get(_LOG_LEVEL_ENV, _DEFAULT_LOG_LEVEL)
    return Settings.from_paths(get_paths(), log_level=log_level)
