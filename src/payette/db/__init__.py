# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Database layer: schema, migrations, and synchronous sqlite3 query helpers.

This package owns everything that talks to Payette's single SQLite database —
the system of record — via the standard
library synchronous :mod:`sqlite3` driver (no async, no ORM). It provides:

* :func:`connect` — a context manager yielding a connection with
  ``PRAGMA foreign_keys = ON`` and ``PRAGMA journal_mode = WAL`` set.
* :func:`init_db` — ensure the database exists and run pending migrations.
* :func:`run_migrations` / :class:`Migration` / :data:`MIGRATIONS` — the ordered,
  idempotent migration runner and definitions.
* :func:`execute` / :func:`fetch_one` / :func:`fetch_all` — small, fully
  parameterized query helpers (DB plumbing only; service CRUD comes later).

Conventions
-----------
Money is stored as TEXT canonical decimal strings (never float); all SQL is
parameterized; new schema is added via new migrations, never by editing an
applied one.
"""

from __future__ import annotations

from payette.db.connection import (
    connect,
    execute,
    fetch_all,
    fetch_one,
    init_db,
)
from payette.db.gate import DatabaseLockedError
from payette.db.migrations import MIGRATIONS, Migration, run_migrations

__all__ = [
    "MIGRATIONS",
    "DatabaseLockedError",
    "Migration",
    "connect",
    "execute",
    "fetch_all",
    "fetch_one",
    "init_db",
    "run_migrations",
]
