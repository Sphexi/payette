# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The encrypted vault file format and its cryptographic operations.

A Payette *vault* (``payette.paydb``) is the whole SQLite database encrypted at
rest. On-disk layout::

    magic        b"PAYETTE1"            (8 bytes, format identifier)
    header_len   uint32 big-endian      (4 bytes)
    header       header_len bytes       (UTF-8 JSON: KDF params, salt, wrapped
                                         DEK, nonces, vault_id, format_version)
    body         AES-256-GCM-SIV(...)   (ciphertext+tag of the raw SQLite bytes)

The **entire framed header** (``magic || header_len || header``) is the body's
additional-authenticated-data, so any header tampering fails the body's tag. The
DEK wrap independently binds the salt and KDF parameters (see
:mod:`payette.security.keys`).

Design points enforced here:

* A fresh CSPRNG nonce is generated on every body encryption; AES-256-GCM-SIV is
  nonce-misuse-resistant as an extra guard.
* Wrong password → :class:`AuthenticationError`; malformed / truncated / tampered
  / foreign file → :class:`VaultCorruptError`. The raw vault bytes are **never**
  handed to SQLite.
* A random ``vault_id`` is stamped at creation and preserved across re-seal,
  password change, and key rotation; the working-file recovery path uses it to
  refuse folding an orphan into a different vault.

At single-employer scale the plaintext database is a few megabytes, so operating
on the whole file in memory (rather than streaming) is deliberate and adequate.
"""

from __future__ import annotations

import base64
import binascii
import json
import secrets
import struct
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV

from payette.security.errors import VaultCorruptError
from payette.security.keys import (
    KDF_NAME,
    KdfParams,
    derive_kek,
    generate_dek,
    generate_nonce,
    generate_salt,
    unwrap_dek,
    validate_kdf_params,
    wrap_dek,
)

MAGIC = b"PAYETTE1"
_MAGIC_LEN = len(MAGIC)
_LEN_STRUCT = struct.Struct(">I")  # 4-byte big-endian header length.
FORMAT_VERSION = 1
VAULT_ID_SIZE = 16

# A sanity ceiling on the JSON header length read from disk, so a corrupt length
# prefix cannot make us try to read a gigabyte header. The real header is < 1 KiB.
_MAX_HEADER_LEN = 64 * 1024


def _b64e(raw: bytes) -> str:
    """Return the standard base64 text for ``raw``."""
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: object, field: str) -> bytes:
    """Decode a base64 header field, failing closed on anything malformed.

    Args:
        text: The value pulled from the parsed header (expected to be a string).
        field: The field name, for the error message (never a secret value).

    Returns:
        The decoded bytes.

    Raises:
        VaultCorruptError: If the value is missing, not a string, or not valid
            base64.
    """
    if not isinstance(text, str):
        raise VaultCorruptError(f"Vault header field {field!r} is missing or malformed.")
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise VaultCorruptError(f"Vault header field {field!r} is not valid base64.") from exc


@dataclass(frozen=True, slots=True)
class VaultHeader:
    """The parsed, validated header of a vault file.

    Attributes:
        vault_id: Random per-vault identifier (hex), stable for the vault's life.
        params: Validated Argon2id cost parameters.
        salt: The Argon2id salt.
        wrapped_dek: The DEK wrapped under the password-derived KEK.
        dek_nonce: The nonce used to wrap the DEK.
        body_nonce: The nonce used to encrypt the database body.
    """

    vault_id: str
    params: KdfParams
    salt: bytes
    wrapped_dek: bytes
    dek_nonce: bytes
    body_nonce: bytes


@dataclass(frozen=True, slots=True)
class UnlockedVault:
    """The result of a successful unlock: plaintext plus the material to re-seal.

    Attributes:
        plaintext: The decrypted raw SQLite database bytes.
        dek: The recovered data-encryption key (kept in memory only).
        header: The vault's header, reused when re-sealing so the ``vault_id``,
            salt, KDF params, and DEK wrapping are preserved.
    """

    plaintext: bytes
    dek: bytes
    header: VaultHeader


def _encode_body(dek: bytes, body_nonce: bytes, plaintext: bytes, framed_header: bytes) -> bytes:
    """Encrypt the database body, authenticating the framed header as AAD."""
    return AESGCMSIV(dek).encrypt(body_nonce, plaintext, framed_header)


def _frame(header_bytes: bytes) -> bytes:
    """Return ``magic || header_len || header_bytes`` — the AAD and file prefix."""
    return MAGIC + _LEN_STRUCT.pack(len(header_bytes)) + header_bytes


def _header_to_json(header: VaultHeader) -> bytes:
    """Serialise a header to canonical UTF-8 JSON bytes.

    ``sort_keys`` and compact separators make the bytes deterministic; the exact
    bytes produced here are what get authenticated, and the exact bytes read back
    from disk are what get verified — the two need not be byte-identical because
    verification always uses the on-disk bytes, but determinism keeps writes
    stable and diff-friendly.
    """
    payload: dict[str, Any] = {
        "format_version": FORMAT_VERSION,
        "vault_id": header.vault_id,
        "kdf": KDF_NAME,
        "time_cost": header.params.time_cost,
        "memory_cost": header.params.memory_cost,
        "parallelism": header.params.parallelism,
        "salt": _b64e(header.salt),
        "wrapped_dek": _b64e(header.wrapped_dek),
        "dek_nonce": _b64e(header.dek_nonce),
        "body_nonce": _b64e(header.body_nonce),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _assemble(header: VaultHeader, dek: bytes, plaintext: bytes) -> bytes:
    """Build the full vault bytes for ``plaintext`` under ``header``/``dek``."""
    header_bytes = _header_to_json(header)
    framed = _frame(header_bytes)
    body = _encode_body(dek, header.body_nonce, plaintext, framed)
    return framed + body


def _build_fresh(
    plaintext: bytes, dek: bytes, vault_id: str, password: str
) -> tuple[bytes, UnlockedVault]:
    """Assemble a vault with fresh wrapping (new salt/KEK) around ``dek``.

    Runs the (expensive) Argon2id derivation, so it is used only when the
    password wrapping must change — creation, password change, and key rotation —
    never on the hot close/save path (:func:`seal_vault`, which reuses the wrap).

    Args:
        plaintext: The raw SQLite database bytes to protect.
        dek: The data-encryption key to wrap (reused for change-password, fresh
            for creation/rotation).
        vault_id: The vault identifier to stamp (new for creation, preserved for
            change/rotate).
        password: The master password whose KEK wraps ``dek``.

    Returns:
        A ``(vault_bytes, unlocked)`` pair — the file bytes and the matching
        :class:`UnlockedVault` for continued use in a live session.
    """
    params = KdfParams.default()
    salt = generate_salt()
    kek = derive_kek(password, salt, params)
    wrapped_dek, dek_nonce = wrap_dek(dek, kek, salt, params)
    header = VaultHeader(
        vault_id=vault_id,
        params=params,
        salt=salt,
        wrapped_dek=wrapped_dek,
        dek_nonce=dek_nonce,
        body_nonce=generate_nonce(),
    )
    vault_bytes = _assemble(header, dek, plaintext)
    return vault_bytes, UnlockedVault(plaintext=plaintext, dek=dek, header=header)


def create_vault(plaintext: bytes, password: str) -> bytes:
    """Create a brand-new vault protecting ``plaintext`` with ``password``.

    Generates a fresh DEK, salt, and ``vault_id`` at the default KDF cost.

    Args:
        plaintext: The raw SQLite database bytes to protect.
        password: The operator's chosen master password.

    Returns:
        The complete vault file bytes, ready to write atomically.
    """
    vault_bytes, _unlocked = _build_fresh(
        plaintext, generate_dek(), secrets.token_hex(VAULT_ID_SIZE), password
    )
    return vault_bytes


def reseal(
    plaintext: bytes, *, dek: bytes, vault_id: str, password: str
) -> tuple[bytes, UnlockedVault]:
    """Re-encrypt live plaintext into a freshly-wrapped vault (new salt/KEK).

    The session layer uses this for change-password (reuse ``dek``) and key
    rotation (a new ``dek``) without going back to disk. Returns the new
    :class:`UnlockedVault` so the live session can keep operating.

    Args:
        plaintext: The current raw SQLite database bytes.
        dek: The data-encryption key to wrap.
        vault_id: The vault identifier to preserve.
        password: The master password whose KEK wraps ``dek``.

    Returns:
        A ``(vault_bytes, unlocked)`` pair.
    """
    return _build_fresh(plaintext, dek, vault_id, password)


def _parse_header(vault_bytes: bytes) -> tuple[VaultHeader, bytes, bytes]:
    """Parse and validate the header, returning ``(header, framed_header, body)``.

    Raises:
        VaultCorruptError: For a bad magic marker, an implausible header length, a
            truncated file, unparseable JSON, an unknown format version, or
            out-of-range KDF parameters.
    """
    if len(vault_bytes) < _MAGIC_LEN + _LEN_STRUCT.size:
        raise VaultCorruptError("Vault file is too short to be valid.")
    if vault_bytes[:_MAGIC_LEN] != MAGIC:
        raise VaultCorruptError("Not a Payette vault (bad file marker).")

    (header_len,) = _LEN_STRUCT.unpack(vault_bytes[_MAGIC_LEN : _MAGIC_LEN + _LEN_STRUCT.size])
    if header_len == 0 or header_len > _MAX_HEADER_LEN:
        raise VaultCorruptError("Vault header length is implausible (corrupt file).")

    header_start = _MAGIC_LEN + _LEN_STRUCT.size
    body_start = header_start + header_len
    if len(vault_bytes) < body_start:
        raise VaultCorruptError("Vault file is truncated (header incomplete).")

    header_bytes = vault_bytes[header_start:body_start]
    framed_header = vault_bytes[:body_start]
    body = vault_bytes[body_start:]

    try:
        raw = json.loads(header_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise VaultCorruptError("Vault header is not valid JSON.") from exc
    if not isinstance(raw, dict):
        raise VaultCorruptError("Vault header is malformed.")

    if raw.get("format_version") != FORMAT_VERSION:
        raise VaultCorruptError("Unsupported vault format version.")

    params = validate_kdf_params(
        kdf=_require_str(raw, "kdf"),
        time_cost=_require_int(raw, "time_cost"),
        memory_cost=_require_int(raw, "memory_cost"),
        parallelism=_require_int(raw, "parallelism"),
    )
    header = VaultHeader(
        vault_id=_require_str(raw, "vault_id"),
        params=params,
        salt=_b64d(raw.get("salt"), "salt"),
        wrapped_dek=_b64d(raw.get("wrapped_dek"), "wrapped_dek"),
        dek_nonce=_b64d(raw.get("dek_nonce"), "dek_nonce"),
        body_nonce=_b64d(raw.get("body_nonce"), "body_nonce"),
    )
    return header, framed_header, body


def _require_str(raw: dict[str, Any], field: str) -> str:
    """Return a required string header field or raise ``VaultCorruptError``."""
    value = raw.get(field)
    if not isinstance(value, str):
        raise VaultCorruptError(f"Vault header field {field!r} is missing or malformed.")
    return value


def _require_int(raw: dict[str, Any], field: str) -> int:
    """Return a required integer header field or raise ``VaultCorruptError``."""
    value = raw.get(field)
    # ``bool`` is an ``int`` subclass; reject it so ``true`` isn't read as 1.
    if not isinstance(value, int) or isinstance(value, bool):
        raise VaultCorruptError(f"Vault header field {field!r} is missing or malformed.")
    return value


def unlock_vault(vault_bytes: bytes, password: str) -> UnlockedVault:
    """Unlock a vault, returning its plaintext and the material to re-seal it.

    Args:
        vault_bytes: The complete vault file bytes.
        password: The operator's master password.

    Returns:
        The :class:`UnlockedVault` with decrypted plaintext, DEK, and header.

    Raises:
        AuthenticationError: The password is wrong (DEK unwrap tag failed).
        VaultCorruptError: The file is malformed/truncated/tampered/foreign, or
            the body authentication tag fails.
    """
    header, framed_header, body = _parse_header(vault_bytes)

    kek = derive_kek(password, header.salt, header.params)
    dek = unwrap_dek(header.wrapped_dek, header.dek_nonce, kek, header.salt, header.params)

    try:
        plaintext = AESGCMSIV(dek).decrypt(header.body_nonce, body, framed_header)
    except InvalidTag as exc:
        # The password unwrapped the DEK, so the body itself is damaged/tampered.
        raise VaultCorruptError("Vault body failed its integrity check (corrupt file).") from exc

    return UnlockedVault(plaintext=plaintext, dek=dek, header=header)


def decrypt_with_dek(vault_bytes: bytes, dek: bytes) -> bytes:
    """Decrypt a vault body with a known DEK, skipping password derivation.

    Used to cheaply verify that a freshly-written vault re-decrypts *before* the
    plaintext working copy is wiped — an Argon2 pass would be wasteful here since
    the DEK is already in hand. Not an authentication of the password (any DEK is
    accepted); only the body integrity tag is checked.

    Args:
        vault_bytes: The complete vault file bytes.
        dek: The data-encryption key that encrypted the body.

    Returns:
        The decrypted raw SQLite database bytes.

    Raises:
        VaultCorruptError: The header is malformed or the body tag fails.
    """
    header, framed_header, body = _parse_header(vault_bytes)
    try:
        return AESGCMSIV(dek).decrypt(header.body_nonce, body, framed_header)
    except InvalidTag as exc:
        raise VaultCorruptError("Re-encrypted vault failed its integrity check.") from exc


def seal_vault(plaintext: bytes, unlocked: UnlockedVault) -> bytes:
    """Re-encrypt ``plaintext`` into a vault, reusing the unlocked key material.

    This is the normal *save/close* path: the DEK, salt, KDF params, ``vault_id``,
    and DEK wrapping are all preserved; only a fresh ``body_nonce`` is generated
    for the new body ciphertext.

    Args:
        plaintext: The current raw SQLite database bytes to protect.
        unlocked: The material from the matching :func:`unlock_vault`.

    Returns:
        The complete vault file bytes, ready to write atomically.
    """
    prior = unlocked.header
    header = VaultHeader(
        vault_id=prior.vault_id,
        params=prior.params,
        salt=prior.salt,
        wrapped_dek=prior.wrapped_dek,
        dek_nonce=prior.dek_nonce,
        body_nonce=generate_nonce(),
    )
    return _assemble(header, unlocked.dek, plaintext)


def change_password(vault_bytes: bytes, old_password: str, new_password: str) -> bytes:
    """Return the vault re-protected under ``new_password``, keeping the DEK.

    Re-derives the KEK from a new salt and re-wraps the *same* DEK, then
    re-encrypts the body. A holder of an *old copy* of the vault can still open it
    with the old password (same DEK) — for suspected compromise use
    :func:`rotate_key` instead.

    Args:
        vault_bytes: The current vault file bytes.
        old_password: The current master password (verified here).
        new_password: The replacement master password.

    Returns:
        The complete re-protected vault file bytes.

    Raises:
        AuthenticationError: ``old_password`` is wrong.
        VaultCorruptError: The vault is malformed/tampered.
    """
    unlocked = unlock_vault(vault_bytes, old_password)
    vault_bytes_new, _unlocked = _build_fresh(
        unlocked.plaintext, unlocked.dek, unlocked.header.vault_id, new_password
    )
    return vault_bytes_new


def rotate_key(vault_bytes: bytes, password: str) -> bytes:
    """Return the vault re-encrypted under a brand-new DEK (full key rotation).

    Generates a new DEK and re-encrypts the whole body, wrapping the new DEK under
    the same password (fresh salt). Use this — not :func:`change_password` — when
    the previous key material may be compromised.

    Args:
        vault_bytes: The current vault file bytes.
        password: The current master password (verified here).

    Returns:
        The complete re-keyed vault file bytes.

    Raises:
        AuthenticationError: ``password`` is wrong.
        VaultCorruptError: The vault is malformed/tampered.
    """
    unlocked = unlock_vault(vault_bytes, password)
    vault_bytes_new, _unlocked = _build_fresh(
        unlocked.plaintext, generate_dek(), unlocked.header.vault_id, password
    )
    return vault_bytes_new


def read_vault_id(vault_bytes: bytes) -> str:
    """Return the ``vault_id`` from a vault's header without unlocking it.

    The id is non-secret. **Security note:** the header is only structurally parsed
    here, not authenticated (the body's GCM-SIV tag is not checked), so the value
    is attacker-mutable in a tampered file. Never use this in a security decision.
    Orphan binding deliberately uses the *authenticated* ``vault_id`` from a full
    :func:`unlock_vault` instead; this helper exists only for read-only tooling.

    Raises:
        VaultCorruptError: The header is malformed.
    """
    header, _framed, _body = _parse_header(vault_bytes)
    return header.vault_id
