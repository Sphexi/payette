# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Ed25519 detached signing and verify-before-load for tax-config files.

The downloadable annual tax-config (``tax_config.json`` — see
:mod:`payette.engine.tax_config`) can reach the app from three places with three
different trust levels:

* **Fetched from the project repo** (the *producer pipeline*) — untrusted
  network input, so it **must** carry a valid Ed25519 signature made with the
  project's private key and verify against the **public key bundled in
  ``payette.exe``** before it is trusted. An unsigned or tampered download is
  refused (:mod:`payette.services.tax_config_service`).
* **Imported from disk** (the self-service longevity path) — a file the operator
  deliberately chose is the operator's responsibility, so a signature is
  *optional*: a valid sibling signature marks it **verified**, its absence marks
  it **unverified** ("unofficial — you are responsible for these figures"). A
  *present but invalid* signature is a tamper signal and is refused.
* **Built locally from CRA CSVs** (the existing *Download CRA Edition* flow) — the
  operator fetched the CSVs from canada.ca and the app assembled the config on the
  operator's own machine; there is no project signature, so it is **unverified**
  (the same "you built this locally" responsibility as a disk import).

This module is the crypto primitive layer: keypair generation, PEM (de)serialize,
detached sign/verify over the exact config bytes, resolving the bundled public key,
and the on-disk *signature status* the UI badges an edition with. It never touches
the database or the vault; enforcement (refuse an unverified download) lives at the
service boundary.

**Signature file convention.** A config's detached signature sits beside it as
``<config>.sig`` — e.g. ``tax_config.json`` → ``tax_config.json.sig`` — holding the
**raw 64-byte** Ed25519 signature over the config file's exact bytes.

**Key material.** The **public** key is bundled read-only in the exe
(``assets/keys/tax_config_signing_key.pub``, PEM). The **private** key is never in
the repo or the exe — it lives only in the ``build-tax-config`` GitHub Action's
``TAX_CONFIG_SIGNING_KEY`` secret (secrets live in the environment only, never in code).
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from payette.paths import bundled_assets_dir

# --- On-disk conventions ---------------------------------------------------
# A detached signature sits beside its config as ``<name>.sig`` (raw 64 bytes).
SIGNATURE_SUFFIX = ".sig"
# The bundled public-key asset (PEM) resolved via ``bundled_assets_dir()``.
PUBLIC_KEY_DIRNAME = "keys"
PUBLIC_KEY_FILENAME = "tax_config_signing_key.pub"

# --- Signature status a registered edition is badged with ------------------
SignatureStatus = Literal["verified", "unverified"]
STATUS_VERIFIED: SignatureStatus = "verified"
STATUS_UNVERIFIED: SignatureStatus = "unverified"


class ConfigSignatureError(Exception):
    """A tax-config signature is missing, malformed, or does not verify.

    Raised by the verify path when a signature that is *required* (a repo
    download) or *present* (a disk import that ships a ``.sig``) fails to verify
    against the trusted public key. Never carries key material.
    """


# ---------------------------------------------------------------------------
# Keypair generation / PEM (de)serialization (used by the producer CLI + tests;
# the app itself only ever needs the public key).
# ---------------------------------------------------------------------------
def generate_keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    """Return a fresh ``(private_key, public_key)`` Ed25519 pair.

    Used by the ``build-tax-config`` producer's ``keygen`` command to mint the
    project signing key, and by tests to sign fixtures with an ephemeral key.
    """
    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def private_key_to_pem(private_key: Ed25519PrivateKey) -> bytes:
    """Serialize a private key to unencrypted PKCS#8 PEM (for the CI secret)."""
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def public_key_to_pem(public_key: Ed25519PublicKey) -> bytes:
    """Serialize a public key to SubjectPublicKeyInfo PEM (the bundled asset)."""
    return public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )


def load_private_key_pem(pem: bytes) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from PEM bytes.

    Raises:
        ConfigSignatureError: If the PEM is not a valid Ed25519 private key.
    """
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except Exception as exc:  # malformed PEM, wrong algorithm, etc.
        raise ConfigSignatureError("Invalid Ed25519 private-key PEM.") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise ConfigSignatureError("Signing key is not an Ed25519 private key.")
    return key


def load_public_key_pem(pem: bytes) -> Ed25519PublicKey:
    """Load an Ed25519 public key from PEM bytes.

    Raises:
        ConfigSignatureError: If the PEM is not a valid Ed25519 public key.
    """
    try:
        key = serialization.load_pem_public_key(pem)
    except Exception as exc:
        raise ConfigSignatureError("Invalid Ed25519 public-key PEM.") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise ConfigSignatureError("Trusted key is not an Ed25519 public key.")
    return key


# ---------------------------------------------------------------------------
# Detached sign / verify over exact bytes.
# ---------------------------------------------------------------------------
def sign_bytes(private_key: Ed25519PrivateKey, data: bytes) -> bytes:
    """Return the raw 64-byte detached Ed25519 signature over ``data``."""
    return private_key.sign(data)


def verify_bytes(public_key: Ed25519PublicKey, data: bytes, signature: bytes) -> bool:
    """Return whether ``signature`` is a valid Ed25519 signature of ``data``.

    Never raises for a bad signature — returns ``False`` (a wrong-length or
    non-matching signature is an expected untrusted-input outcome).
    """
    try:
        public_key.verify(signature, data)
    except InvalidSignature:
        return False
    return True


# ---------------------------------------------------------------------------
# Bundled public key resolution.
# ---------------------------------------------------------------------------
def bundled_public_key_path() -> Path:
    """Return the path of the public-key asset bundled in the exe / source tree."""
    return bundled_assets_dir() / PUBLIC_KEY_DIRNAME / PUBLIC_KEY_FILENAME


def load_bundled_public_key() -> Ed25519PublicKey | None:
    """Return the bundled project public key, or ``None`` if it is absent.

    A missing/unreadable key means the app cannot verify any download — the
    service treats that as "verification unavailable" and refuses repo fetches
    (fail closed), rather than trusting an unverifiable file.
    """
    path = bundled_public_key_path()
    if not path.is_file():
        return None
    try:
        return load_public_key_pem(path.read_bytes())
    except ConfigSignatureError:
        return None


# ---------------------------------------------------------------------------
# Config-file signature helpers (operate on the exact on-disk bytes).
# ---------------------------------------------------------------------------
def signature_path_for(config_path: Path) -> Path:
    """Return the detached-signature path beside ``config_path`` (``<name>.sig``)."""
    return config_path.with_name(config_path.name + SIGNATURE_SUFFIX)


def verify_detached(
    config_bytes: bytes,
    signature: bytes,
    *,
    public_key: Ed25519PublicKey | None = None,
) -> bool:
    """Verify config bytes against a detached signature and a trusted key.

    Args:
        config_bytes: The exact bytes the signature was made over.
        signature: The raw detached Ed25519 signature.
        public_key: The trusted key; defaults to the bundled project key. When no
            key is available (``None`` and none bundled), verification fails.

    Returns:
        ``True`` only when a trusted key is available and the signature verifies.
    """
    key = public_key if public_key is not None else load_bundled_public_key()
    if key is None:
        return False
    return verify_bytes(key, config_bytes, signature)


def verify_config_file(
    config_path: Path,
    *,
    public_key: Ed25519PublicKey | None = None,
) -> bool:
    """Verify an on-disk config against its sibling ``.sig`` and a trusted key.

    Returns ``False`` (never raises) when the signature file is absent, unreadable,
    or does not verify — the caller decides whether that is a refusal (a download)
    or merely an *unverified* badge (a disk import).
    """
    if not config_path.is_file():
        return False
    sig_path = signature_path_for(config_path)
    if not sig_path.is_file():
        return False
    try:
        config_bytes = config_path.read_bytes()
        signature = sig_path.read_bytes()
    except OSError:
        return False
    return verify_detached(config_bytes, signature, public_key=public_key)


def edition_signature_status(
    edition_dir: Path,
    config_filename: str,
    *,
    public_key: Ed25519PublicKey | None = None,
) -> SignatureStatus:
    """Return the badge status for an edition directory's config.

    ``"verified"`` iff the directory's config has a sibling signature that
    verifies against the trusted (bundled) key; otherwise ``"unverified"`` — the
    status shown for a locally-built (CSV download) or unsigned disk-imported
    config, which is legitimate but the operator's own responsibility.
    """
    config_path = edition_dir / config_filename
    if verify_config_file(config_path, public_key=public_key):
        return STATUS_VERIFIED
    return STATUS_UNVERIFIED
