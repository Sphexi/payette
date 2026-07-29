# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""At-rest encryption and password-unlock for Payette's database.

The operator's data lives in an encrypted **vault** (``payette.paydb``) beside the
executable and is decrypted into a private working file only between File → Open
and File → Close.

Public surface:

* :class:`VaultSession` — the lifecycle orchestrator the application drives.
* :class:`OpenOutcome` — the result of an unlock (whether an orphan was recovered).
* The typed error hierarchy (:class:`VaultError` and subclasses) callers catch.
* :func:`validate_password_strength` / :data:`MIN_PASSWORD_LENGTH` — the setup
  policy, reused by the UI's live strength hint.

The low-level crypto (:mod:`payette.security.vault`, :mod:`~payette.security.keys`)
is deliberately not re-exported here; import it directly where the byte-level
format is needed (tests, tooling).
"""

from __future__ import annotations

from payette.security.errors import (
    AuthenticationError,
    OrphanConflictError,
    VaultAlreadyExistsError,
    VaultBusyError,
    VaultCorruptError,
    VaultError,
    VaultLockedError,
    WeakPasswordError,
)
from payette.security.policy import MIN_PASSWORD_LENGTH, validate_password_strength
from payette.security.session import OpenOutcome, VaultSession

__all__ = [
    "MIN_PASSWORD_LENGTH",
    "AuthenticationError",
    "OpenOutcome",
    "OrphanConflictError",
    "VaultAlreadyExistsError",
    "VaultBusyError",
    "VaultCorruptError",
    "VaultError",
    "VaultLockedError",
    "VaultSession",
    "WeakPasswordError",
    "validate_password_strength",
]
