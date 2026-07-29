# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Typed error hierarchy for the at-rest encryption / unlock layer.

Every failure in the vault path raises one of these, and callers must **never**
swallow them and fall back to reading raw bytes as a database (the security
review's "no silent plaintext fallback" invariant). The distinction between
:class:`AuthenticationError` (the password was wrong) and
:class:`VaultCorruptError` (the file is damaged/tampered/foreign) is what the UI
uses to tell the operator whether to re-enter the password or to suspect a bad
file — but neither is ever recovered from by trusting unverified bytes.
"""

from __future__ import annotations


class VaultError(Exception):
    """Base class for every at-rest-encryption failure."""


class AuthenticationError(VaultError):
    """The supplied password could not unlock the vault.

    Raised when the Argon2id-derived key fails to authenticate (unwrap) the
    data-encryption key — the AES-GCM-SIV tag check fails. This is the expected,
    benign "wrong password" outcome; it never carries the password or any key
    material in its message.
    """


class VaultCorruptError(VaultError):
    """The vault file is malformed, truncated, tampered with, or unrecognised.

    Raised for a bad magic marker, an unknown format version, unparseable or
    out-of-range header fields, a truncated body, or a failed authentication tag
    on the body ciphertext. The vault is never opened as a plaintext database in
    this case — the failure is surfaced to the operator instead.
    """


class VaultLockedError(VaultError):
    """An operation needing an unlocked vault was attempted while locked."""


class VaultAlreadyExistsError(VaultError):
    """First-run setup was asked to create a vault where one already exists."""


class VaultBusyError(VaultError):
    """Another Payette instance already holds this vault open (single-instance)."""


class WeakPasswordError(VaultError):
    """The proposed master password fails the minimum-strength policy."""


class OrphanConflictError(VaultError):
    """A leftover working file belongs to a different vault than the one opening.

    Recovery would corrupt the vault by folding in unrelated data, so it is
    refused; the operator must move or remove the stray working file. Never raised
    when the orphan matches the vault (that case is recovered automatically).
    """
