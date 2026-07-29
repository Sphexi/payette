# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Password-based key derivation and data-key wrapping.

Implements the two-level key hierarchy:

* A random 256-bit **data-encryption key (DEK)** encrypts the database body.
* A **key-encryption key (KEK)** is derived from the operator's master password
  with **Argon2id** (memory-hard) over a per-vault random salt, and *wraps*
  (AES-256-GCM-SIV encrypts) the DEK.

Password change re-derives the KEK (new salt) and re-wraps the same DEK. The DEK
itself is only replaced by an explicit key rotation.

Security notes carried from the design review:

* **KDF parameters read from a vault header are attacker-controllable** (someone
  holding the file can edit them). :func:`validate_kdf_params` clamps them to a
  sane range *before* they reach Argon2, so a crafted ``memory_cost`` can never
  trigger a multi-gigabyte allocation (DoS). Values are rejected — not silently
  clamped down — so a tampered header fails closed as a :class:`VaultCorruptError`.
* Wrapping binds the salt and KDF parameters as additional authenticated data, so
  a params/salt swap fails the tag rather than being silently accepted.
* All random material comes from the CSPRNG (:mod:`secrets` / :func:`os.urandom`),
  never :mod:`random`.
"""

from __future__ import annotations

import os
import secrets
import sys
from dataclasses import dataclass

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV

from payette.security.errors import AuthenticationError, VaultCorruptError

# --- Sizes (bytes) ---------------------------------------------------------
DEK_SIZE = 32  # AES-256 data-encryption key.
KEK_SIZE = 32  # AES-256 key-encryption key (Argon2id output length).
SALT_SIZE = 16  # Per-vault Argon2id salt.
NONCE_SIZE = 12  # 96-bit nonce for AES-GCM-SIV.

# --- Argon2id parameters ---------------------------------------------------
# Committed floor from the security review: 256 MiB / t=3 / p=4. Stored in the
# vault header so they can be raised later without breaking existing vaults.
KDF_NAME = "argon2id"
DEFAULT_TIME_COST = 3
DEFAULT_MEMORY_COST = 256 * 1024  # KiB → 256 MiB.
DEFAULT_PARALLELISM = 4

# Hard bounds enforced on parameters loaded from a (possibly hostile) header.
# The lower bounds are the OWASP Argon2id floor; the upper bounds cap resource
# use so a tampered header cannot exhaust memory or CPU.
_MIN_TIME_COST = 2
_MAX_TIME_COST = 10
_MIN_MEMORY_COST = 19 * 1024  # 19 MiB (OWASP floor).
_MAX_MEMORY_COST = 1024 * 1024  # 1 GiB ceiling.
_MIN_PARALLELISM = 1
_MAX_PARALLELISM = 16

# Test-only speed switch. Argon2id at the committed 256 MiB cost makes the test
# suite (many create/open cycles) dominated by KDF time. When this environment
# variable is set (only ``tests/conftest.py`` does so), new vaults are created at
# the OWASP *floor* parameters instead — still memory-hard and valid, just
# minimal, so tests run quickly. Production never sets it and always uses the full
# committed cost below.
#
# The switch is honoured **only in a source/dev run**. A packaged build
# (``sys.frozen`` — the PyInstaller ``payette.exe``) ignores it unconditionally,
# so a stray or attacker-set environment variable can never downgrade the KDF
# cost of a vault created or re-keyed by the shipped executable.
_TEST_FAST_KDF_ENV = "PAYETTE_KDF_TEST_FAST"


def _use_fast_test_kdf() -> bool:
    """Return whether the test-only fast-KDF switch is active.

    Active only in a non-frozen (source/dev or test) run with
    :data:`_TEST_FAST_KDF_ENV` set. A frozen/packaged build (``sys.frozen``)
    always returns ``False`` regardless of the environment, so the shipped
    ``payette.exe`` unconditionally uses the full committed Argon2id cost.
    """
    if getattr(sys, "frozen", False):
        return False
    return bool(os.environ.get(_TEST_FAST_KDF_ENV))


@dataclass(frozen=True, slots=True)
class KdfParams:
    """Argon2id cost parameters for one vault (persisted in its header).

    Attributes:
        time_cost: Argon2id iterations.
        memory_cost: Argon2id memory in KiB.
        parallelism: Argon2id lanes. A *cost* parameter (not a thread count), so
            derivation is deterministic regardless of the opening machine's core
            count — portability is unaffected.
    """

    time_cost: int
    memory_cost: int
    parallelism: int

    @classmethod
    def default(cls) -> KdfParams:
        """Return the parameters for a newly created vault.

        The committed production cost (256 MiB / t=3 / p=4), unless the test-only
        :data:`_TEST_FAST_KDF_ENV` switch is active (see :func:`_use_fast_test_kdf`),
        in which case the OWASP-floor parameters are used so the test suite is not
        dominated by KDF time. The switch is ignored in a frozen/packaged build, so
        ``payette.exe`` always returns the full committed cost. The floor parameters
        remain valid (they pass :func:`validate_kdf_params`), so vaults created
        under the switch open normally.
        """
        if _use_fast_test_kdf():
            return cls(
                time_cost=_MIN_TIME_COST,
                memory_cost=_MIN_MEMORY_COST,
                parallelism=_MIN_PARALLELISM,
            )
        return cls(
            time_cost=DEFAULT_TIME_COST,
            memory_cost=DEFAULT_MEMORY_COST,
            parallelism=DEFAULT_PARALLELISM,
        )

    def aad(self, salt: bytes) -> bytes:
        """Return the additional-authenticated-data binding these params + salt.

        Used when wrapping/unwrapping the DEK so a header that swaps the salt or
        cost parameters fails the authentication tag instead of being accepted.

        Args:
            salt: The Argon2id salt for this vault.

        Returns:
            A deterministic byte string over ``(kdf, time, memory, parallelism)``
            and the salt.
        """
        prefix = f"{KDF_NAME}|{self.time_cost}|{self.memory_cost}|{self.parallelism}|"
        return prefix.encode("ascii") + salt


def validate_kdf_params(kdf: str, time_cost: int, memory_cost: int, parallelism: int) -> KdfParams:
    """Validate KDF fields from a vault header, failing closed on anything odd.

    The header is attacker-controllable, so this runs *before* Argon2 is invoked.

    Args:
        kdf: The KDF name; only ``"argon2id"`` is accepted.
        time_cost: Argon2id iterations.
        memory_cost: Argon2id memory in KiB.
        parallelism: Argon2id lanes.

    Returns:
        The validated :class:`KdfParams`.

    Raises:
        VaultCorruptError: If the KDF is not Argon2id or any parameter falls
            outside the accepted range (a tampered or unsupported header).
    """
    if kdf != KDF_NAME:
        raise VaultCorruptError("Unsupported key-derivation function in vault header.")
    if not (_MIN_TIME_COST <= time_cost <= _MAX_TIME_COST):
        raise VaultCorruptError("Vault header time_cost is out of the accepted range.")
    if not (_MIN_MEMORY_COST <= memory_cost <= _MAX_MEMORY_COST):
        raise VaultCorruptError("Vault header memory_cost is out of the accepted range.")
    if not (_MIN_PARALLELISM <= parallelism <= _MAX_PARALLELISM):
        raise VaultCorruptError("Vault header parallelism is out of the accepted range.")
    return KdfParams(time_cost=time_cost, memory_cost=memory_cost, parallelism=parallelism)


def generate_salt() -> bytes:
    """Return a fresh random Argon2id salt."""
    return secrets.token_bytes(SALT_SIZE)


def generate_dek() -> bytes:
    """Return a fresh random 256-bit data-encryption key."""
    return secrets.token_bytes(DEK_SIZE)


def generate_nonce() -> bytes:
    """Return a fresh random 96-bit nonce for AES-GCM-SIV.

    A new nonce is generated for *every* encryption; nonces are never cached or
    reused. AES-GCM-SIV is additionally nonce-misuse-resistant, so an accidental
    repeat degrades gracefully rather than catastrophically.
    """
    return secrets.token_bytes(NONCE_SIZE)


def derive_kek(password: str, salt: bytes, params: KdfParams) -> bytes:
    """Derive the 256-bit key-encryption key from the master password.

    Args:
        password: The operator's master password.
        salt: The per-vault Argon2id salt.
        params: The validated Argon2id cost parameters.

    Returns:
        The 32-byte KEK.
    """
    return hash_secret_raw(
        secret=password.encode("utf-8"),
        salt=salt,
        time_cost=params.time_cost,
        memory_cost=params.memory_cost,
        parallelism=params.parallelism,
        hash_len=KEK_SIZE,
        type=Type.ID,
    )


def wrap_dek(dek: bytes, kek: bytes, salt: bytes, params: KdfParams) -> tuple[bytes, bytes]:
    """Wrap (encrypt) the DEK under the KEK with AES-256-GCM-SIV.

    Args:
        dek: The 256-bit data-encryption key to protect.
        kek: The 256-bit key-encryption key derived from the password.
        salt: The Argon2id salt (bound into the wrap as AAD).
        params: The Argon2id parameters (bound into the wrap as AAD).

    Returns:
        A ``(wrapped_dek, nonce)`` pair; store both in the vault header.
    """
    nonce = generate_nonce()
    wrapped = AESGCMSIV(kek).encrypt(nonce, dek, params.aad(salt))
    return wrapped, nonce


def unwrap_dek(
    wrapped_dek: bytes, nonce: bytes, kek: bytes, salt: bytes, params: KdfParams
) -> bytes:
    """Unwrap (decrypt) the DEK, raising cleanly on a wrong password.

    Args:
        wrapped_dek: The wrapped DEK from the header.
        nonce: The wrap nonce from the header.
        kek: The KEK derived from the supplied password.
        salt: The Argon2id salt (must match what was wrapped).
        params: The Argon2id parameters (must match what was wrapped).

    Returns:
        The recovered 32-byte DEK.

    Raises:
        AuthenticationError: If the tag check fails — the password is wrong (or
            the salt/params were tampered with). Never leaks key material.
    """
    try:
        return AESGCMSIV(kek).decrypt(nonce, wrapped_dek, params.aad(salt))
    except InvalidTag as exc:
        raise AuthenticationError("Incorrect password.") from exc
