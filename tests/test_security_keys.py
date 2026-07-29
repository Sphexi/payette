"""Tests for password key derivation and DEK wrapping."""

from __future__ import annotations

import sys

import pytest

from payette.security import keys as keys_module
from payette.security.errors import AuthenticationError, VaultCorruptError
from payette.security.keys import (
    _MIN_MEMORY_COST,
    _MIN_PARALLELISM,
    _MIN_TIME_COST,
    _TEST_FAST_KDF_ENV,
    DEFAULT_MEMORY_COST,
    DEFAULT_PARALLELISM,
    DEFAULT_TIME_COST,
    DEK_SIZE,
    KEK_SIZE,
    KdfParams,
    derive_kek,
    generate_dek,
    generate_nonce,
    generate_salt,
    unwrap_dek,
    validate_kdf_params,
    wrap_dek,
)

_FULL_COST = KdfParams(
    time_cost=DEFAULT_TIME_COST,
    memory_cost=DEFAULT_MEMORY_COST,
    parallelism=DEFAULT_PARALLELISM,
)
_FAST_COST = KdfParams(
    time_cost=_MIN_TIME_COST,
    memory_cost=_MIN_MEMORY_COST,
    parallelism=_MIN_PARALLELISM,
)


class TestParamValidation:
    def test_committed_defaults_pass_validation(self) -> None:
        # The committed production parameters must always validate (independent of
        # the test-only fast-KDF switch that changes KdfParams.default()).
        params = validate_kdf_params(
            "argon2id", DEFAULT_TIME_COST, DEFAULT_MEMORY_COST, DEFAULT_PARALLELISM
        )
        assert params == KdfParams(
            time_cost=DEFAULT_TIME_COST,
            memory_cost=DEFAULT_MEMORY_COST,
            parallelism=DEFAULT_PARALLELISM,
        )

    def test_non_argon2id_rejected(self) -> None:
        with pytest.raises(VaultCorruptError):
            validate_kdf_params("scrypt", 3, DEFAULT_MEMORY_COST, 4)

    @pytest.mark.parametrize(
        ("time_cost", "memory_cost", "parallelism"),
        [
            (1, DEFAULT_MEMORY_COST, 4),  # time_cost below floor.
            (99, DEFAULT_MEMORY_COST, 4),  # time_cost above ceiling.
            (3, 1024, 4),  # memory below OWASP floor.
            (3, 8 * 1024 * 1024, 4),  # memory above 1 GiB ceiling.
            (3, DEFAULT_MEMORY_COST, 0),  # parallelism below floor.
            (3, DEFAULT_MEMORY_COST, 99),  # parallelism above ceiling.
        ],
    )
    def test_out_of_range_rejected(
        self, time_cost: int, memory_cost: int, parallelism: int
    ) -> None:
        with pytest.raises(VaultCorruptError):
            validate_kdf_params("argon2id", time_cost, memory_cost, parallelism)


class TestDerivationDeterminism:
    def test_same_password_and_salt_derive_same_kek(self) -> None:
        salt = generate_salt()
        params = KdfParams.default()
        assert derive_kek("hunter2hunter2", salt, params) == derive_kek(
            "hunter2hunter2", salt, params
        )

    def test_different_salt_derives_different_kek(self) -> None:
        params = KdfParams.default()
        k1 = derive_kek("hunter2hunter2", generate_salt(), params)
        k2 = derive_kek("hunter2hunter2", generate_salt(), params)
        assert k1 != k2
        assert len(k1) == KEK_SIZE


class TestWrapUnwrap:
    def test_wrap_then_unwrap_recovers_dek(self) -> None:
        salt = generate_salt()
        params = KdfParams.default()
        kek = derive_kek("hunter2hunter2", salt, params)
        dek = generate_dek()
        assert len(dek) == DEK_SIZE
        wrapped, nonce = wrap_dek(dek, kek, salt, params)
        assert wrapped != dek
        assert unwrap_dek(wrapped, nonce, kek, salt, params) == dek

    def test_unwrap_with_wrong_kek_raises_authentication(self) -> None:
        salt = generate_salt()
        params = KdfParams.default()
        kek = derive_kek("right-password-x", salt, params)
        other = derive_kek("wrong-password-x", salt, params)
        dek = generate_dek()
        wrapped, nonce = wrap_dek(dek, kek, salt, params)
        with pytest.raises(AuthenticationError):
            unwrap_dek(wrapped, nonce, other, salt, params)

    def test_unwrap_with_swapped_salt_aad_raises(self) -> None:
        # The salt is bound as AAD, so unwrapping under a different salt fails even
        # with the correct KEK bytes.
        salt = generate_salt()
        params = KdfParams.default()
        kek = derive_kek("right-password-x", salt, params)
        dek = generate_dek()
        wrapped, nonce = wrap_dek(dek, kek, salt, params)
        with pytest.raises(AuthenticationError):
            unwrap_dek(wrapped, nonce, kek, generate_salt(), params)


class TestDefaultParamsFrozenGuard:
    """The test-only fast-KDF switch must never weaken a packaged build.

    ``KdfParams.default()`` honours :data:`_TEST_FAST_KDF_ENV` only in a
    source/dev run; a frozen build (``sys.frozen``, the shipped ``payette.exe``)
    ignores it and always returns the full committed Argon2id cost.
    """

    def test_env_set_and_not_frozen_returns_fast_params(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ensure we are not "frozen" for this case (the attribute is normally
        # absent in a source run).
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.setenv(_TEST_FAST_KDF_ENV, "1")
        assert keys_module._use_fast_test_kdf() is True
        assert KdfParams.default() == _FAST_COST

    def test_env_set_but_frozen_returns_full_cost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Simulate the packaged .exe: sys.frozen is True. Even with the env var
        # set, default() must return the full committed cost — never the floor.
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setenv(_TEST_FAST_KDF_ENV, "1")
        assert keys_module._use_fast_test_kdf() is False
        assert KdfParams.default() == _FULL_COST

    def test_frozen_without_env_returns_full_cost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.delenv(_TEST_FAST_KDF_ENV, raising=False)
        assert keys_module._use_fast_test_kdf() is False
        assert KdfParams.default() == _FULL_COST

    def test_no_env_and_not_frozen_returns_full_cost(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.delenv(_TEST_FAST_KDF_ENV, raising=False)
        assert keys_module._use_fast_test_kdf() is False
        assert KdfParams.default() == _FULL_COST


def test_nonces_are_unique_across_calls() -> None:
    nonces = {generate_nonce() for _ in range(100)}
    assert len(nonces) == 100
