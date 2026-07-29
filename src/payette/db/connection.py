# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Synchronous SQLite connection management for Payette.

This module owns the low-level plumbing for talking to the single SQLite
database that is Payette's system of record, using the standard-library
synchronous :mod:`sqlite3` driver (no async, no ORM):

* A :func:`connect` context manager that opens a connection at the configured
  path and, **on every connection**, enables foreign-key enforcement
  (``PRAGMA foreign_keys = ON``) and Write-Ahead Logging
  (``PRAGMA journal_mode = WAL``).
* An :func:`init_db` function that ensures the database's parent directory
  exists and applies all pending schema migrations.
* Small, generic, fully parameterized query helpers (:func:`execute`,
  :func:`fetch_one`, :func:`fetch_all`). These are DB plumbing only — service
  layer CRUD lives in ``services/`` and is built in later sessions.

Design notes
------------
* **Money is never stored as float.** Monetary columns are TEXT holding a
  canonical ``decimal.Decimal`` string; this module is agnostic to the
  value and simply passes parameters through unchanged.
* **Parameterized SQL only.** Every helper takes an explicit
  ``parameters`` iterable; callers must never interpolate values into SQL.
* Connections open in SQLite *autocommit* mode (``isolation_level=None``) so the
  migration runner can drive explicit ``BEGIN``/``COMMIT`` transactions and get
  atomic, transactional DDL. Service-layer code manages its own transactions.
* **Thread affinity.** A :class:`sqlite3.Connection` must not be shared across
  threads. Each thread — the GUI thread and every QThread/QThreadPool worker —
  opens its own connection via :func:`connect`.
  Connections are created with ``check_same_thread=False`` so a connection may
  legitimately be opened in one place and used by a single worker, but callers
  must still never use one connection from two threads concurrently.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from payette.config import get_settings
from payette.db import gate
from payette.db.migrations import run_migrations
from payette.logging import get_logger

_logger = get_logger("payette.db")

# The SQLite special filename that opens a private, in-memory database. It must
# be passed as the exact string ":memory:" — a ``Path(":memory:")`` would name a
# real file instead — so we compare against it before doing any filesystem work.
_IN_MEMORY: str = ":memory:"


def _resolve_target(db_path: Path | str | None) -> Path | str:
    """Return the connection target, falling back to the configured DB path.

    An explicit ``db_path`` is always honoured (tests, migrations, and the vault
    session all pass one). For a default connection (``db_path is None``) the
    :mod:`payette.db.gate` decides: while a vault is unlocked it returns the
    decrypted working file; while gating is enabled but locked it raises
    :class:`~payette.db.gate.DatabaseLockedError` (never silently opening — and so
    auto-creating — a default database); when gating is disabled (the test suite
    and legacy behaviour) it falls back to ``settings.db_path``.

    Args:
        db_path: An explicit database path or SQLite target. When ``None`` the
            vault gate (or the legacy default) resolves the target.

    Returns:
        The database target to hand to :func:`sqlite3.connect` — either a
        :class:`~pathlib.Path` to a file or the literal string ``":memory:"``.

    Raises:
        DatabaseLockedError: ``db_path`` is ``None``, gating is enabled, and no
            vault is unlocked.
    """
    if db_path is not None:
        return db_path
    gated = gate.resolve_default()
    if gated is not None:
        return gated
    return get_settings().db_path


@contextmanager
def connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Open a configured SQLite connection as a context manager.

    On every connection this enables foreign-key enforcement and WAL journaling
    and installs :class:`sqlite3.Row` as the row factory
    so callers can access columns by name. The connection opens in autocommit
    mode (``isolation_level=None``) to give callers explicit transaction control.

    Args:
        db_path: Database file path or SQLite target. Defaults to
            ``settings.db_path`` when omitted. Pass the literal string
            ``":memory:"`` for a private in-memory database (used by tests).

    Yields:
        An open :class:`sqlite3.Connection`, closed automatically on exit.
    """
    target = _resolve_target(db_path)
    conn = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        # Per-connection PRAGMAs. foreign_keys is a per-connection setting and
        # MUST be set every time; journal_mode=WAL is persisted on the database
        # file but is cheap and safe to reassert on each connection.
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        # Keep SQLite's transient sorter/temp b-trees in memory rather than
        # spilling them as plaintext temp files into the OS temp directory — that
        # would leak decrypted payroll data outside the controlled working
        # directory while the vault is unlocked.
        conn.execute("PRAGMA temp_store = MEMORY")
        yield conn
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> None:
    """Ensure the database exists and is migrated to the latest schema.

    Creates the parent directory for a file-backed database if needed, opens a
    connection (applying the standard PRAGMAs), and runs any pending migrations.
    Safe to call on every application startup: migrations are idempotent, so a
    second call against an up-to-date database is a no-op.

    Args:
        db_path: Database file path or SQLite target. Defaults to
            ``settings.db_path`` when omitted.
    """
    target = _resolve_target(db_path)
    if isinstance(target, Path) and str(target) != _IN_MEMORY:
        target.parent.mkdir(parents=True, exist_ok=True)

    with connect(target) as conn:
        applied = run_migrations(conn)

    if applied:
        _logger.info("db_migrations_applied", versions=applied)
    else:
        _logger.info("db_migrations_up_to_date")


def execute(
    conn: sqlite3.Connection,
    sql: str,
    parameters: Iterable[Any] | None = None,
) -> sqlite3.Cursor:
    """Execute a single parameterized statement and return its cursor.

    Args:
        conn: An open connection from :func:`connect`.
        sql: A SQL statement using ``?`` placeholders for all values.
        parameters: Values bound to the statement's placeholders. Never
            interpolate values into ``sql`` directly.

    Returns:
        The :class:`sqlite3.Cursor` produced by the statement.
    """
    return conn.execute(sql, tuple(parameters) if parameters is not None else ())


def fetch_one(
    conn: sqlite3.Connection,
    sql: str,
    parameters: Iterable[Any] | None = None,
) -> sqlite3.Row | None:
    """Run a parameterized query and return its first row, or ``None``.

    Args:
        conn: An open connection from :func:`connect`.
        sql: A SQL query using ``?`` placeholders for all values.
        parameters: Values bound to the query's placeholders.

    Returns:
        The first result row as a :class:`sqlite3.Row`, or ``None`` if the query
        returned no rows.
    """
    cursor = conn.execute(sql, tuple(parameters) if parameters is not None else ())
    try:
        # ``sqlite3.Cursor.fetchone`` is typed as ``Any``; the row factory is
        # ``sqlite3.Row`` (set in ``connect``), so annotate the concrete type.
        row: sqlite3.Row | None = cursor.fetchone()
    finally:
        cursor.close()
    return row


def fetch_all(
    conn: sqlite3.Connection,
    sql: str,
    parameters: Iterable[Any] | None = None,
) -> list[sqlite3.Row]:
    """Run a parameterized query and return all rows.

    Args:
        conn: An open connection from :func:`connect`.
        sql: A SQL query using ``?`` placeholders for all values.
        parameters: Values bound to the query's placeholders.

    Returns:
        A list of result rows as :class:`sqlite3.Row` objects (empty if none).
    """
    cursor = conn.execute(sql, tuple(parameters) if parameters is not None else ())
    try:
        rows = cursor.fetchall()
    finally:
        cursor.close()
    return list(rows)
