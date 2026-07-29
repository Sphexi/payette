"""Tests for the vault session lifecycle.

Exercises the whole locked/unlocked flow through the real DB gate: creation,
close/seal/wipe, portability across "machines", wrong-password safety, crash
orphan recovery vs. conflict, verify-before-wipe on a failed save, and the
change-password / rotate paths. These are the guardrails for the "no silent
plaintext fallback / no data loss" invariants.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path

import pytest

from payette.db import DatabaseLockedError, connect, gate
from payette.paths import AppPaths, ensure_app_dirs
from payette.security import (
    AuthenticationError,
    OpenOutcome,
    VaultAlreadyExistsError,
    VaultError,
    VaultSession,
    WeakPasswordError,
)
from payette.security.errors import OrphanConflictError, VaultLockedError

_PASSWORD = "correct horse battery staple"


@pytest.fixture
def vault_session(app_paths: AppPaths) -> Iterator[VaultSession]:
    """A gated vault session over the isolated test paths, cleaned up after."""
    ensure_app_dirs(app_paths)
    gate.enable()
    session = VaultSession(app_paths)
    try:
        yield session
    finally:
        session._lock.release()
        gate.disable()


def _write_row(value: str) -> None:
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t (v) VALUES (?)", (value,))


def _read_rows() -> list[str]:
    with connect() as conn:
        return [r[0] for r in conn.execute("SELECT v FROM t ORDER BY id").fetchall()]


class TestCreateAndGate:
    def test_locked_connect_raises(self, vault_session: VaultSession) -> None:
        with pytest.raises(DatabaseLockedError), connect():
            pass

    def test_create_unlocks_and_writes_vault(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        assert vault_session.is_unlocked()
        assert vault_session.vault_exists()
        _write_row("hello")
        assert _read_rows() == ["hello"]

    def test_weak_password_rejected(self, vault_session: VaultSession) -> None:
        with pytest.raises(WeakPasswordError):
            vault_session.create("short")
        assert not vault_session.vault_exists()

    def test_double_create_refused(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        with pytest.raises(VaultAlreadyExistsError):
            vault_session.create(_PASSWORD)

    def test_select_vault_targets_a_chosen_file(
        self, vault_session: VaultSession, tmp_path: Path
    ) -> None:
        alt = tmp_path / "portable.pdb"
        vault_session.select_vault(alt)
        assert vault_session.vault_path == alt
        vault_session.create(_PASSWORD)
        assert alt.exists()
        # The default location is unchanged and still empty.
        assert vault_session.default_vault_path != alt
        assert not vault_session.default_vault_path.exists()

    def test_select_vault_refused_while_unlocked(
        self, vault_session: VaultSession, tmp_path: Path
    ) -> None:
        vault_session.create(_PASSWORD)
        with pytest.raises(VaultLockedError):
            vault_session.select_vault(tmp_path / "other.pdb")


class TestCloseAndReopen:
    def test_close_seals_wipes_and_relocks(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        _write_row("secret-046454286")
        vault_session.close()

        assert not vault_session.is_unlocked()
        assert not vault_session.working_db_path.exists()
        assert not vault_session.working_db_path.with_name(
            vault_session.working_db_path.name + "-wal"
        ).exists()
        # Vault at rest is ciphertext.
        raw = vault_session.vault_path.read_bytes()
        assert b"secret-046454286" not in raw
        with pytest.raises(DatabaseLockedError), connect():
            pass

    def test_reopen_returns_the_same_data(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        _write_row("persisted")
        vault_session.close()

        outcome = vault_session.open(_PASSWORD)
        assert isinstance(outcome, OpenOutcome) and outcome.recovered is False
        assert _read_rows() == ["persisted"]

    def test_wrong_password_open_is_safe(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        vault_session.close()
        with pytest.raises(AuthenticationError):
            vault_session.open("the wrong password")
        assert not vault_session.is_unlocked()
        assert not vault_session.working_db_path.exists()


class TestPortability:
    def test_vault_opens_on_a_different_machine_with_the_password(
        self, vault_session: VaultSession, app_paths: AppPaths, tmp_path: Path
    ) -> None:
        vault_session.create(_PASSWORD)
        _write_row("portable-data")
        vault_session.close()

        # Simulate a second machine: a fresh working dir + a copied vault file,
        # with no shared key material of any kind.
        other_root = tmp_path / "machine_b"
        other = dataclasses.replace(
            app_paths,
            vault_path=other_root / "payette.pdb",
            working_dir=other_root / "open",
            working_db_path=other_root / "open" / "payette.db",
        )
        other.vault_path.parent.mkdir(parents=True, exist_ok=True)
        other.working_dir.mkdir(parents=True, exist_ok=True)
        other.vault_path.write_bytes(vault_session.vault_path.read_bytes())

        session_b = VaultSession(other)
        try:
            session_b.open(_PASSWORD)
            assert _read_rows() == ["portable-data"]
        finally:
            session_b._lock.release()
            gate.clear_active_database()


class TestCrashRecovery:
    def _simulate_crash(self, session: VaultSession) -> None:
        """Emulate a hard crash: drop the lock + gate but leave the working file."""
        session._lock.release()
        session._unlocked = None
        gate.clear_active_database()

    def test_orphan_recovered_on_next_open(
        self, vault_session: VaultSession, app_paths: AppPaths
    ) -> None:
        vault_session.create(_PASSWORD)
        _write_row("saved")
        vault_session.close()
        vault_session.open(_PASSWORD)
        _write_row("added-just-before-crash")
        self._simulate_crash(vault_session)

        fresh = VaultSession(app_paths)
        try:
            outcome = fresh.open(_PASSWORD)
            assert outcome.recovered is True
            assert _read_rows() == ["saved", "added-just-before-crash"]
        finally:
            fresh._lock.release()
            gate.clear_active_database()

    def test_orphan_from_a_different_vault_is_refused(
        self, vault_session: VaultSession, app_paths: AppPaths
    ) -> None:
        vault_session.create(_PASSWORD)
        _write_row("v1")
        vault_session.close()
        vault_session.open(_PASSWORD)
        _write_row("mid-session")
        self._simulate_crash(vault_session)
        # Now overwrite the vault-id sidecar so the orphan looks like it belongs
        # to a different vault.
        sidecar = app_paths.working_db_path.with_name(app_paths.working_db_path.name + ".vaultid")
        sidecar.write_text("0" * 32, encoding="ascii")

        fresh = VaultSession(app_paths)
        try:
            with pytest.raises(OrphanConflictError):
                fresh.open(_PASSWORD)
            assert not fresh.is_unlocked()
        finally:
            fresh._lock.release()
            gate.clear_active_database()


class TestVerifyBeforeWipe:
    def test_failed_vault_write_keeps_working_file(
        self, vault_session: VaultSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vault_session.create(_PASSWORD)
        _write_row("must-not-be-lost")

        import payette.security.session as session_module

        def _boom(_src: object, _dst: object) -> None:
            raise OSError("simulated persistent sharing violation")

        monkeypatch.setattr(session_module.os, "replace", _boom)
        with pytest.raises(VaultError):
            vault_session.close()

        # The working file (the only current copy) MUST still be present.
        assert vault_session.working_db_path.exists()

    def test_unverifiable_written_vault_keeps_working_file(
        self, vault_session: VaultSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # If the just-written vault does not read back correctly, the wipe is
        # refused and the working file (the only good copy) is kept.
        vault_session.create(_PASSWORD)
        _write_row("must-survive-a-bad-write")

        import payette.security.session as session_module

        monkeypatch.setattr(session_module, "decrypt_with_dek", lambda *_a, **_k: b"corrupted")
        with pytest.raises(VaultError):
            vault_session.close()
        assert vault_session.working_db_path.exists()

    def test_tmp_write_failure_keeps_working_file(
        self, vault_session: VaultSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vault_session.create(_PASSWORD)
        _write_row("keep-me")

        import payette.security.session as session_module

        original_open = session_module.Path.open

        def _fail_tmp_open(self: Path, *args: object, **kwargs: object) -> object:
            if self.name.endswith(".tmp"):
                raise OSError("simulated disk full")
            return original_open(self, *args, **kwargs)

        monkeypatch.setattr(session_module.Path, "open", _fail_tmp_open)
        with pytest.raises(VaultError):
            vault_session.close()
        assert vault_session.working_db_path.exists()


class TestOrphanSidecarFallback:
    def test_missing_sidecar_but_identical_working_file_opens(
        self, vault_session: VaultSession, app_paths: AppPaths
    ) -> None:
        # A crash between writing the working file and stamping its sidecar leaves
        # a working file byte-identical to the vault; opening should adopt it
        # (no conflict), since there is nothing to recover.
        vault_session.create(_PASSWORD)
        _write_row("baseline")
        vault_session.close()
        vault_session.open(_PASSWORD)
        # Simulate a crash and delete the sidecar, leaving the working file as-is.
        sidecar = app_paths.working_db_path.with_name(app_paths.working_db_path.name + ".vaultid")
        # Re-seal so the working file matches the vault exactly, then drop sidecar.
        vault_session._lock.release()
        vault_session._unlocked = None
        gate.clear_active_database()
        sidecar.unlink()
        # Make the working file identical to the freshly decrypted vault plaintext.
        from payette.security.vault import unlock_vault

        plaintext = unlock_vault(app_paths.vault_path.read_bytes(), _PASSWORD).plaintext
        app_paths.working_db_path.write_bytes(plaintext)

        fresh = VaultSession(app_paths)
        try:
            outcome = fresh.open(_PASSWORD)
            assert outcome.recovered is False
            assert _read_rows() == ["baseline"]
        finally:
            fresh._lock.release()
            gate.clear_active_database()


class TestChangePasswordAndRotate:
    def test_change_password_from_live_session(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        _write_row("data")
        vault_session.change_password(_PASSWORD, "brand new passphrase 55")
        vault_session.close()

        with pytest.raises(AuthenticationError):
            vault_session.open(_PASSWORD)
        vault_session.open("brand new passphrase 55")
        assert _read_rows() == ["data"]

    def test_change_password_wrong_current_rejected(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        with pytest.raises(AuthenticationError):
            vault_session.change_password("nope nope nope", "brand new passphrase 55")

    def test_rotate_key_keeps_data(self, vault_session: VaultSession) -> None:
        vault_session.create(_PASSWORD)
        _write_row("data")
        vault_session.rotate_key(_PASSWORD)
        vault_session.close()
        vault_session.open(_PASSWORD)
        assert _read_rows() == ["data"]
