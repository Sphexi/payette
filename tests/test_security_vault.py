"""Tests for the vault file format and cryptographic operations.

Extensive rigor on the crypto/key paths: round-trips with real data, every
failure mode (wrong password, corruption, truncation, bad magic, unknown version,
hostile KDF parameters), fresh-nonce guarantees, and the change-password / rotate
paths. The overriding invariant under test: a wrong password or a damaged file is
*always* a typed error and *never* a silent plaintext result.
"""

from __future__ import annotations

import base64
import json
import struct

import pytest

from payette.security import vault as v
from payette.security.errors import AuthenticationError, VaultCorruptError

_PASSWORD = "correct horse battery staple"
_PLAINTEXT = b"SQLite format 3\x00" + b"employee SIN 046454286 banking 12345" * 64


def _rebuild_with_header(vault_bytes: bytes, mutate: dict[str, object]) -> bytes:
    """Return a vault whose JSON header is patched with ``mutate`` (body kept)."""
    (header_len,) = struct.unpack(">I", vault_bytes[8:12])
    header = json.loads(vault_bytes[12 : 12 + header_len].decode("utf-8"))
    header.update(mutate)
    new_header = json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body = vault_bytes[12 + header_len :]
    return v.MAGIC + struct.pack(">I", len(new_header)) + new_header + body


class TestRoundTrip:
    def test_create_and_unlock_returns_original_plaintext(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        unlocked = v.unlock_vault(blob, _PASSWORD)
        assert unlocked.plaintext == _PLAINTEXT

    def test_vault_is_ciphertext_at_rest(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        # The recognizable plaintext must not appear anywhere in the vault bytes.
        assert b"046454286" not in blob
        assert b"SQLite format 3" not in blob
        assert blob.startswith(v.MAGIC)

    def test_reseal_preserves_vault_id_and_uses_a_fresh_body_nonce(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        unlocked = v.unlock_vault(blob, _PASSWORD)
        sealed = v.seal_vault(_PLAINTEXT + b"!", unlocked)
        reopened = v.unlock_vault(sealed, _PASSWORD)
        assert reopened.plaintext == _PLAINTEXT + b"!"
        assert reopened.header.vault_id == unlocked.header.vault_id
        assert reopened.header.body_nonce != unlocked.header.body_nonce

    def test_two_creations_use_distinct_salts_and_ids(self) -> None:
        a = v.unlock_vault(v.create_vault(_PLAINTEXT, _PASSWORD), _PASSWORD)
        b = v.unlock_vault(v.create_vault(_PLAINTEXT, _PASSWORD), _PASSWORD)
        assert a.header.salt != b.header.salt
        assert a.header.vault_id != b.header.vault_id


class TestWrongPassword:
    def test_wrong_password_raises_authentication_error(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        with pytest.raises(AuthenticationError):
            v.unlock_vault(blob, "not the password")

    def test_error_message_carries_no_key_or_password(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        try:
            v.unlock_vault(blob, "not the password")
        except AuthenticationError as exc:
            assert _PASSWORD not in str(exc)
            assert "not the password" not in str(exc)


class TestCorruption:
    def test_flipped_body_byte_raises_corrupt(self) -> None:
        blob = bytearray(v.create_vault(_PLAINTEXT, _PASSWORD))
        blob[-1] ^= 0x01
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(bytes(blob), _PASSWORD)

    def test_truncated_body_raises_corrupt(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(blob[:-16], _PASSWORD)

    def test_truncated_header_raises_corrupt(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(blob[:20], _PASSWORD)

    def test_bad_magic_raises_corrupt(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(b"NOTAVALT" + blob[8:], _PASSWORD)

    def test_empty_file_raises_corrupt(self) -> None:
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(b"", _PASSWORD)

    def test_unknown_format_version_raises_corrupt(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        tampered = _rebuild_with_header(blob, {"format_version": 999})
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(tampered, _PASSWORD)

    def test_malformed_header_json_raises_corrupt(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        (header_len,) = struct.unpack(">I", blob[8:12])
        garbage = b"{not json"
        tampered = v.MAGIC + struct.pack(">I", len(garbage)) + garbage + blob[12 + header_len :]
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(tampered, _PASSWORD)


class TestHostileKdfParameters:
    def test_absurd_memory_cost_is_rejected_before_argon2(self) -> None:
        # A crafted header with a multi-gigabyte memory cost must fail closed
        # (never attempt the allocation).
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        tampered = _rebuild_with_header(blob, {"memory_cost": 8 * 1024 * 1024 * 1024})
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(tampered, _PASSWORD)

    def test_unknown_kdf_is_rejected(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        tampered = _rebuild_with_header(blob, {"kdf": "scrypt"})
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(tampered, _PASSWORD)

    def test_non_integer_parallelism_is_rejected(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        tampered = _rebuild_with_header(blob, {"parallelism": "lots"})
        with pytest.raises(VaultCorruptError):
            v.unlock_vault(tampered, _PASSWORD)


class TestChangePasswordAndRotate:
    def test_change_password_switches_password_keeps_data(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        changed = v.change_password(blob, _PASSWORD, "a whole new passphrase 99")
        with pytest.raises(AuthenticationError):
            v.unlock_vault(changed, _PASSWORD)
        reopened = v.unlock_vault(changed, "a whole new passphrase 99")
        assert reopened.plaintext == _PLAINTEXT
        assert reopened.header.vault_id == v.read_vault_id(blob)

    def test_change_password_rejects_wrong_current(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        with pytest.raises(AuthenticationError):
            v.change_password(blob, "wrong current", "a whole new passphrase 99")

    def test_rotate_key_changes_dek_keeps_data_and_password(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        before = v.unlock_vault(blob, _PASSWORD)
        rotated = v.rotate_key(blob, _PASSWORD)
        after = v.unlock_vault(rotated, _PASSWORD)
        assert after.plaintext == _PLAINTEXT
        assert after.dek != before.dek
        assert after.header.vault_id == before.header.vault_id

    def test_reseal_helper_round_trips(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        unlocked = v.unlock_vault(blob, _PASSWORD)
        new_bytes, new_unlocked = v.reseal(
            _PLAINTEXT + b"x", dek=unlocked.dek, vault_id=unlocked.header.vault_id, password="pw"
        )
        assert new_unlocked.header.vault_id == unlocked.header.vault_id
        assert v.unlock_vault(new_bytes, "pw").plaintext == _PLAINTEXT + b"x"


class TestVaultId:
    def test_read_vault_id_matches_unlocked_header(self) -> None:
        blob = v.create_vault(_PLAINTEXT, _PASSWORD)
        assert v.read_vault_id(blob) == v.unlock_vault(blob, _PASSWORD).header.vault_id

    def test_read_vault_id_on_garbage_raises(self) -> None:
        with pytest.raises(VaultCorruptError):
            v.read_vault_id(b"not a vault at all")


def test_body_nonce_is_base64_and_12_bytes() -> None:
    blob = v.create_vault(_PLAINTEXT, _PASSWORD)
    (header_len,) = struct.unpack(">I", blob[8:12])
    header = json.loads(blob[12 : 12 + header_len].decode("utf-8"))
    assert len(base64.b64decode(header["body_nonce"])) == 12
