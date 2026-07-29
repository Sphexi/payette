# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Persistence for operator application settings.

Reads and writes the ``app_settings`` key/value table through the shared
:mod:`payette.db` helpers, exchanging typed
:class:`~payette.models.settings.AppSettings` objects with callers. The table
stores one TEXT value per key; this service serialises to and from that space via
:meth:`AppSettings.to_mapping` / :meth:`AppSettings.from_mapping`.

Named ``load_app_settings`` / ``save_app_settings`` (not ``get_settings``) to
avoid confusion with :func:`payette.config.get_settings`, which returns the fixed
app-data *layout* rather than operator preferences.
"""

from __future__ import annotations

from pathlib import Path

from payette.db import connect, execute, fetch_all
from payette.logging import get_logger
from payette.models.settings import AppSettings

_logger = get_logger("payette.services.settings")


def _read_all(db_path: Path | str | None) -> dict[str, str]:
    """Return every ``app_settings`` key/value pair as a plain dict."""
    with connect(db_path) as conn:
        rows = fetch_all(conn, "SELECT key, value FROM app_settings")
    return {str(row["key"]): "" if row["value"] is None else str(row["value"]) for row in rows}


def load_app_settings(*, db_path: Path | str | None = None) -> AppSettings:
    """Return the operator settings, filling defaults for any missing key.

    A fresh (unseeded) database yields the all-defaults :class:`AppSettings`, so
    this is always safe to call.

    Args:
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The typed :class:`AppSettings`.
    """
    return AppSettings.from_mapping(_read_all(db_path))


def save_app_settings(settings: AppSettings, *, db_path: Path | str | None = None) -> AppSettings:
    """Persist every managed settings key and return the stored settings.

    Writes a full snapshot: each key is upserted, so the table always reflects
    the complete :class:`AppSettings`. No sensitive values are involved.

    Args:
        settings: The settings to persist.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The settings as re-read from the database.
    """
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            for key, value in settings.to_mapping().items():
                execute(
                    conn,
                    "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    _logger.info("app_settings_saved")
    return load_app_settings(db_path=db_path)


def seed_default_settings(*, db_path: Path | str | None = None) -> AppSettings:
    """Insert default values for any settings key not already present (first run).

    Idempotent: existing keys are left untouched, so calling this on every
    startup only ever fills gaps. Returns the resulting settings.

    Args:
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The settings after seeding.
    """
    existing = _read_all(db_path)
    defaults = AppSettings().to_mapping()
    missing = {key: value for key, value in defaults.items() if key not in existing}

    if missing:
        with connect(db_path) as conn:
            conn.execute("BEGIN")
            try:
                for key, value in missing.items():
                    execute(
                        conn,
                        "INSERT INTO app_settings (key, value) VALUES (?, ?)",
                        (key, value),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        _logger.info("app_settings_seeded", keys=sorted(missing))

    return load_app_settings(db_path=db_path)
