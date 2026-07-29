"""Tests for the Ed25519 tax-config signing layer."""

from __future__ import annotations

from pathlib import Path

import pytest

from payette.security import config_signing as cs


def test_generate_keypair_and_pem_round_trip() -> None:
    private_key, public_key = cs.generate_keypair()
    priv_pem = cs.private_key_to_pem(private_key)
    pub_pem = cs.public_key_to_pem(public_key)

    # PEMs re-load to keys that still interoperate.
    reloaded_priv = cs.load_private_key_pem(priv_pem)
    reloaded_pub = cs.load_public_key_pem(pub_pem)
    data = b"payette tax config bytes"
    sig = cs.sign_bytes(reloaded_priv, data)
    assert cs.verify_bytes(reloaded_pub, data, sig)


def test_load_private_key_rejects_garbage() -> None:
    with pytest.raises(cs.ConfigSignatureError):
        cs.load_private_key_pem(b"not a pem")


def test_load_public_key_rejects_garbage() -> None:
    with pytest.raises(cs.ConfigSignatureError):
        cs.load_public_key_pem(b"-----BEGIN PUBLIC KEY-----\nnope\n-----END PUBLIC KEY-----\n")


def test_load_public_key_rejects_wrong_algorithm() -> None:
    # An RSA public key PEM is a valid PEM but the wrong algorithm.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_pub_pem = rsa_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    with pytest.raises(cs.ConfigSignatureError):
        cs.load_public_key_pem(rsa_pub_pem)


def test_verify_bytes_good_tampered_and_wrong_key() -> None:
    private_key, public_key = cs.generate_keypair()
    other_priv, _other_pub = cs.generate_keypair()
    data = b'{"label": "2026-01"}'
    sig = cs.sign_bytes(private_key, data)

    assert cs.verify_bytes(public_key, data, sig) is True
    assert cs.verify_bytes(public_key, data + b"x", sig) is False  # tampered payload
    assert cs.verify_bytes(public_key, data, cs.sign_bytes(other_priv, data)) is False
    assert cs.verify_bytes(public_key, data, b"short") is False  # wrong-length sig


def test_bundled_public_key_is_present_and_loads() -> None:
    """The committed public-key asset exists and parses (bundled in the exe)."""
    assert cs.bundled_public_key_path().is_file()
    assert cs.load_bundled_public_key() is not None


def test_load_bundled_public_key_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cs, "bundled_public_key_path", lambda: tmp_path / "missing.pub")
    assert cs.load_bundled_public_key() is None


def test_verify_detached_without_key_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    private_key, _pub = cs.generate_keypair()
    data = b"content"
    sig = cs.sign_bytes(private_key, data)
    monkeypatch.setattr(cs, "load_bundled_public_key", lambda: None)
    # No explicit key and no bundled key → cannot verify → False.
    assert cs.verify_detached(data, sig, public_key=None) is False


def test_verify_config_file_states(tmp_path: Path) -> None:
    private_key, public_key = cs.generate_keypair()
    config_path = tmp_path / "tax_config.json"
    config_path.write_bytes(b'{"label": "2026-01"}')

    # No signature file → False (unverified, not an error).
    assert cs.verify_config_file(config_path, public_key=public_key) is False

    # Valid signature → True.
    sig_path = cs.signature_path_for(config_path)
    sig_path.write_bytes(cs.sign_bytes(private_key, config_path.read_bytes()))
    assert cs.verify_config_file(config_path, public_key=public_key) is True

    # Tampered config → False.
    config_path.write_bytes(b'{"label": "2026-01"} ')
    assert cs.verify_config_file(config_path, public_key=public_key) is False


def test_signature_path_naming() -> None:
    assert cs.signature_path_for(Path("a/b/tax_config.json")).name == "tax_config.json.sig"


def test_edition_signature_status(tmp_path: Path) -> None:
    private_key, public_key = cs.generate_keypair()
    edition_dir = tmp_path / "2026-01"
    edition_dir.mkdir()
    config_path = edition_dir / "tax_config.json"
    config_path.write_bytes(b'{"label": "2026-01"}')

    assert (
        cs.edition_signature_status(edition_dir, "tax_config.json", public_key=public_key)
        == cs.STATUS_UNVERIFIED
    )
    cs.signature_path_for(config_path).write_bytes(
        cs.sign_bytes(private_key, config_path.read_bytes())
    )
    assert (
        cs.edition_signature_status(edition_dir, "tax_config.json", public_key=public_key)
        == cs.STATUS_VERIFIED
    )
