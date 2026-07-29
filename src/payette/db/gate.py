# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The vault gate: which database :func:`payette.db.connect` may open.

Payette's data now lives in an encrypted vault that is *unlocked* into a decrypted
working file only between File → Open and File → Close. This module is the small,
crypto-free authority the connection layer consults to answer "may I open a
database right now, and if so, which file?" — kept separate from the crypto
orchestration in :mod:`payette.security` so the DB layer has no dependency on it.

Two pieces of state:

* **Gating enabled** — the application turns this on at startup (:func:`enable`).
  Until an operator opens the vault, ``connect(None)`` then raises
  :class:`DatabaseLockedError` instead of falling back to a default path. This is
  the guardrail against the ``sqlite3.connect`` "create the file if missing"
  behaviour silently fabricating an empty plaintext database (and later
  overwriting the real vault with that emptiness).
* **Active database** — set to the decrypted working file while unlocked, cleared
  on close.

The **test suite never enables gating** (it passes explicit ``db_path`` values or
relies on the legacy default), so existing behaviour is untouched; only the
running application opts in.
"""

from __future__ import annotations

from pathlib import Path

_gating_enabled: bool = False
_active_db_path: Path | None = None


class DatabaseLockedError(RuntimeError):
    """Raised when a default-path connection is attempted while the vault is locked.

    Signals that no database is open — the operator must unlock the vault (File →
    Open) first. The UI catches this to steer the operator to the unlock flow
    rather than surfacing a raw error.
    """


def enable() -> None:
    """Turn on vault gating (called once at application startup)."""
    global _gating_enabled
    _gating_enabled = True


def disable() -> None:
    """Turn off vault gating and clear any active database.

    Used by tests and teardown so a process that enabled gating can return to the
    default, ungated behaviour.
    """
    global _gating_enabled, _active_db_path
    _gating_enabled = False
    _active_db_path = None


def is_gating_enabled() -> bool:
    """Return whether vault gating is currently enabled."""
    return _gating_enabled


def set_active_database(path: Path) -> None:
    """Mark ``path`` (the decrypted working file) as the open database.

    Args:
        path: The materialized working database file. Callers must set this only
            after a successful decrypt has written the file, never before — the
            connection layer trusts that this file already exists.
    """
    global _active_db_path
    _active_db_path = path


def clear_active_database() -> None:
    """Forget the active database (called on close/lock)."""
    global _active_db_path
    _active_db_path = None


def get_active_database() -> Path | None:
    """Return the active working database path, or ``None`` when locked."""
    return _active_db_path


def is_unlocked() -> bool:
    """Return whether a database is currently open (unlocked)."""
    return _active_db_path is not None


def resolve_default() -> Path | None:
    """Resolve the target for a default (``db_path=None``) connection.

    Returns:
        The active working database when unlocked. When gating is enabled but no
        database is open, this raises rather than returning. When gating is
        disabled (tests / legacy), returns ``None`` so the caller applies its
        own default.

    Raises:
        DatabaseLockedError: Gating is enabled and no vault is unlocked.
    """
    if _active_db_path is not None:
        return _active_db_path
    if _gating_enabled:
        raise DatabaseLockedError("No database is open. Unlock the vault with File → Open first.")
    return None
