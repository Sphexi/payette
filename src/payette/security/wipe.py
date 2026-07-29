# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Best-effort secure deletion of decrypted working files.

When a vault is closed, its decrypted SQLite working file and the WAL/SHM/journal
sidecars must not be left readable on disk. This module overwrites a file's bytes
before unlinking it.

**This is best-effort, by design and by physics.** On modern SSDs (wear
levelling), copy-on-write filesystems, and shadow copies, an overwrite is not
guaranteed to hit the original media blocks. The real guarantee that plaintext
does not persist is the encryption of the vault itself; wiping the working copy
raises the bar against casual recovery and closes the plaintext window quickly.
The whole-file encryption remains the primary control.
"""

from __future__ import annotations

import os
from pathlib import Path

from payette.logging import get_logger

_logger = get_logger("payette.security.wipe")

# The SQLite sidecar suffixes that can accompany a WAL-mode database file.
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

# Overwrite in bounded chunks so a large-ish DB does not build a giant buffer.
_CHUNK = 1024 * 1024


def secure_wipe_file(path: Path) -> None:
    """Overwrite ``path`` with random bytes, then delete it. Best-effort.

    A missing file is a no-op. Any error is logged (without the path's contents)
    and swallowed after a final delete attempt — wiping must never crash the
    close/exit path, and a failure to overwrite still ends in an ``unlink``.

    Args:
        path: The file to overwrite and remove.
    """
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    except OSError as exc:
        _logger.warning("secure_wipe_stat_failed", error_type=type(exc).__name__)
        _best_effort_unlink(path)
        return

    try:
        with path.open("r+b", buffering=0) as handle:
            remaining = size
            while remaining > 0:
                block = os.urandom(min(_CHUNK, remaining))
                handle.write(block)
                remaining -= len(block)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        # Overwrite failed (locked, permissions, disk). Still try to remove it.
        _logger.warning("secure_wipe_overwrite_failed", error_type=type(exc).__name__)

    _best_effort_unlink(path)


def _best_effort_unlink(path: Path) -> None:
    """Delete ``path`` if present, logging (never raising) on failure."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        _logger.warning("secure_wipe_unlink_failed", error_type=type(exc).__name__)


def secure_wipe_working_db(db_path: Path) -> None:
    """Securely wipe a working database file and its WAL/SHM/journal sidecars.

    Args:
        db_path: The decrypted working database file. Its ``-wal``, ``-shm``, and
            ``-journal`` sidecars are wiped alongside it.
    """
    for suffix in _SIDECAR_SUFFIXES:
        secure_wipe_file(db_path.with_name(db_path.name + suffix))
    secure_wipe_file(db_path)
