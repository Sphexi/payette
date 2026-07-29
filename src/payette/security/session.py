# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The vault session: the at-rest encryption lifecycle orchestrator.

:class:`VaultSession` is the single object the application drives to move between
*locked* and *unlocked*. It ties together the crypto (:mod:`payette.security.vault`
/ :mod:`~payette.security.keys`), the decrypted working file, the DB gate
(:mod:`payette.db.gate`), the single-instance lock, and secure wiping.

Lifecycle:

* **create** — first-run: build an empty migrated database, encrypt it into a new
  vault beside the executable, and leave the session unlocked.
* **open** — decrypt the vault into the private working directory, recover a
  matching crash-orphan if present, engage the DB gate, and run migrations.
* **close** — checkpoint the WAL, re-encrypt the working file into the vault
  (atomic, verify-before-wipe), then securely wipe the plaintext working files.
* **change_password / rotate_key** — rewrap or re-key the vault from the live data
  without disturbing the working database.

Invariants enforced here:

* The working file is *materialized by a successful decrypt* before the gate ever
  points at it — the connection layer never auto-creates an empty database.
* The plaintext working file is wiped only **after** a confirmed vault write; a
  failed save keeps the working file (it becomes the next-run recoverable orphan).
* A crash-orphan is folded back only when its ``vault_id`` matches the vault being
  opened; a mismatch is refused, never silently discarded or merged.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

from payette.db import connect, gate, init_db
from payette.logging import get_logger
from payette.paths import AppPaths
from payette.security.errors import (
    OrphanConflictError,
    VaultAlreadyExistsError,
    VaultError,
    VaultLockedError,
)
from payette.security.keys import KdfParams, derive_kek, generate_dek, unwrap_dek
from payette.security.lockfile import SingleInstanceLock
from payette.security.policy import validate_password_strength
from payette.security.vault import (
    UnlockedVault,
    create_vault,
    decrypt_with_dek,
    reseal,
    seal_vault,
    unlock_vault,
)
from payette.security.wipe import secure_wipe_file, secure_wipe_working_db

_logger = get_logger("payette.security.session")

# Sidecar naming and atomic-write retry tuning.
_VAULTID_SUFFIX = ".vaultid"
_TMP_SUFFIX = ".tmp"
_REPLACE_RETRIES = 5
_REPLACE_BACKOFF_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class OpenOutcome:
    """The result of a successful :meth:`VaultSession.open`.

    Attributes:
        recovered: ``True`` when a matching crash-orphan working file was folded
            in (the operator should be told their prior unsaved work was
            recovered), ``False`` for a normal open from the vault.
    """

    recovered: bool


class VaultSession:
    """Owns the locked/unlocked state and the decrypted working file lifecycle."""

    def __init__(self, paths: AppPaths) -> None:
        """Create a locked session bound to ``paths``.

        Args:
            paths: The resolved application paths (vault, working file, etc.).
        """
        self._paths = paths
        self._unlocked: UnlockedVault | None = None
        self._lock = SingleInstanceLock(paths.working_dir)
        # The vault the session acts on. Defaults to the file beside the exe but
        # is selectable (:meth:`select_vault`) so the operator can open a vault
        # copied from another machine or a cloud folder.
        self._vault_path = paths.vault_path

    # --- Queries -----------------------------------------------------------
    @property
    def vault_path(self) -> Path:
        """The encrypted vault file the session currently acts on."""
        return self._vault_path

    @property
    def default_vault_path(self) -> Path:
        """The default vault location (beside the executable / override)."""
        return self._paths.vault_path

    @property
    def working_db_path(self) -> Path:
        """The decrypted working database path (populated only while unlocked)."""
        return self._paths.working_db_path

    def select_vault(self, vault_path: Path) -> None:
        """Point the session at a specific vault file (only while locked).

        Lets the operator open a vault other than the default — e.g. one carried
        from another machine. Refused while unlocked, since the open vault must be
        closed before switching.

        Args:
            vault_path: The vault file to act on next.

        Raises:
            VaultLockedError: A vault is currently open (close it first).
        """
        if self._unlocked is not None:
            raise VaultLockedError("Close the current database before opening another.")
        self._vault_path = vault_path

    def vault_exists(self) -> bool:
        """Return whether the currently-selected vault file exists on disk."""
        return self._vault_path.exists()

    def is_unlocked(self) -> bool:
        """Return whether the vault is currently unlocked."""
        return self._unlocked is not None

    def kdf_params(self) -> KdfParams | None:
        """Return the current vault's Argon2id parameters, or ``None`` if locked."""
        return self._unlocked.header.params if self._unlocked is not None else None

    def vault_id(self) -> str | None:
        """Return the current vault's identifier, or ``None`` if locked."""
        return self._unlocked.header.vault_id if self._unlocked is not None else None

    # --- Lifecycle ---------------------------------------------------------
    def create(self, password: str) -> None:
        """First-run: create the vault and leave the session unlocked.

        Args:
            password: The operator's chosen master password (strength-checked).

        Raises:
            WeakPasswordError: The password fails the strength policy.
            VaultAlreadyExistsError: A vault already exists at the vault path.
            VaultBusyError: Another instance holds the working directory lock.
        """
        validate_password_strength(password)
        if self.vault_exists():
            raise VaultAlreadyExistsError("A protected database already exists.")

        self._paths.working_dir.mkdir(parents=True, exist_ok=True)
        self._lock.acquire()
        try:
            # A leftover working file here would be from an aborted prior setup;
            # start clean so the fresh empty DB is unambiguous.
            secure_wipe_working_db(self.working_db_path)
            init_db(self.working_db_path)  # empty, fully migrated database.
            plaintext = self.working_db_path.read_bytes()
            vault_bytes = create_vault(plaintext, password)
            self._atomic_write_vault(vault_bytes)
            self._unlocked = unlock_vault(vault_bytes, password)
            self._activate()
            _logger.info("vault_created", vault_id=self._unlocked.header.vault_id)
        except BaseException:
            self._lock.release()
            raise

    def open(self, password: str) -> OpenOutcome:
        """Unlock the vault, recovering a matching crash-orphan if present.

        Args:
            password: The operator's master password.

        Returns:
            An :class:`OpenOutcome` recording whether an orphan was recovered.

        Raises:
            AuthenticationError: Wrong password.
            VaultCorruptError: The vault is malformed/truncated/tampered/foreign.
            OrphanConflictError: A working file from a *different* vault is
                present and must be resolved manually.
            VaultBusyError: Another instance holds the working directory lock.
        """
        vault_bytes = self._vault_path.read_bytes()
        # Decrypt FIRST — a wrong password or corrupt file fails here, before any
        # working file is touched or the gate is engaged.
        unlocked = unlock_vault(vault_bytes, password)

        self._paths.working_dir.mkdir(parents=True, exist_ok=True)
        self._lock.acquire()
        try:
            recovered = self._prepare_working_file(unlocked)
            self._unlocked = unlocked
            self._activate()
            # Idempotent: recover the schema forward if the vault predates a
            # migration. A normal open is a no-op.
            init_db(self.working_db_path)
            _logger.info("vault_opened", vault_id=unlocked.header.vault_id, recovered=recovered)
            return OpenOutcome(recovered=recovered)
        except BaseException:
            gate.clear_active_database()
            self._unlocked = None
            self._lock.release()
            raise

    def close(self) -> None:
        """Re-encrypt the working data into the vault, then wipe the plaintext.

        Verify-before-wipe: the working files are wiped only after the vault write
        is confirmed. A failed write keeps the working file so no data is lost.

        Raises:
            VaultLockedError: The vault is not open.
            VaultError: The vault could not be written (working file kept intact).
        """
        unlocked = self._require_unlocked()
        self._checkpoint_working_db()
        plaintext = self.working_db_path.read_bytes()
        vault_bytes = seal_vault(plaintext, unlocked)
        self._atomic_write_vault(vault_bytes)  # raises on failure -> no wipe below.
        self._verify_written_vault(plaintext, unlocked.dek)  # raises -> no wipe below.

        secure_wipe_working_db(self.working_db_path)
        secure_wipe_file(self._vaultid_path())
        gate.clear_active_database()
        self._unlocked = None
        self._lock.release()
        _logger.info("vault_closed", vault_id=unlocked.header.vault_id)

    def change_password(self, current_password: str, new_password: str) -> None:
        """Re-wrap the vault under a new password (same data key), from live data.

        The working database is untouched; only the vault file's wrapping is
        rewritten. A holder of an *older* vault copy can still open it with the old
        password — route suspected key compromise to :meth:`rotate_key` instead.

        Args:
            current_password: The current master password (verified).
            new_password: The replacement password (strength-checked).

        Raises:
            AuthenticationError: ``current_password`` is wrong.
            WeakPasswordError: ``new_password`` fails the strength policy.
            VaultLockedError / VaultError: Locked, or the vault write failed.
        """
        unlocked = self._require_unlocked()
        self._verify_password(current_password, unlocked)
        validate_password_strength(new_password)
        plaintext = self._current_plaintext()
        vault_bytes, new_unlocked = reseal(
            plaintext,
            dek=unlocked.dek,
            vault_id=unlocked.header.vault_id,
            password=new_password,
        )
        self._atomic_write_vault(vault_bytes)
        self._unlocked = new_unlocked
        _logger.info("vault_password_changed", vault_id=new_unlocked.header.vault_id)

    def rotate_key(self, current_password: str) -> None:
        """Re-encrypt the vault under a brand-new data key (full key rotation).

        Use when the previous key material may be compromised. The working
        database is untouched.

        Args:
            current_password: The current master password (verified and reused).

        Raises:
            AuthenticationError: ``current_password`` is wrong.
            VaultLockedError / VaultError: Locked, or the vault write failed.
        """
        unlocked = self._require_unlocked()
        self._verify_password(current_password, unlocked)
        plaintext = self._current_plaintext()
        vault_bytes, new_unlocked = reseal(
            plaintext,
            dek=generate_dek(),
            vault_id=unlocked.header.vault_id,
            password=current_password,
        )
        self._atomic_write_vault(vault_bytes)
        self._unlocked = new_unlocked
        _logger.info("vault_key_rotated", vault_id=new_unlocked.header.vault_id)

    # --- Internals ---------------------------------------------------------
    def _require_unlocked(self) -> UnlockedVault:
        """Return the current :class:`UnlockedVault` or raise if locked."""
        if self._unlocked is None:
            raise VaultLockedError("The vault is not open.")
        return self._unlocked

    def _activate(self) -> None:
        """Point the DB gate at the working file and stamp its vault id."""
        gate.set_active_database(self.working_db_path)
        self._write_vaultid()

    def _prepare_working_file(self, unlocked: UnlockedVault) -> bool:
        """Materialize or recover the working file for ``unlocked``.

        Returns:
            ``True`` if a matching crash-orphan was recovered (kept as-is),
            ``False`` if the working file was freshly written from the vault.

        Raises:
            OrphanConflictError: A working file from a different vault is present.
        """
        if self.working_db_path.exists():
            orphan_id = self._read_vaultid()
            if orphan_id == unlocked.header.vault_id:
                # The orphan holds newer (un-saved-at-crash) data for THIS vault —
                # keep it as the live working file; it re-seals on close.
                _logger.info("vault_orphan_recovered", vault_id=unlocked.header.vault_id)
                return True
            if orphan_id is None and self.working_db_path.read_bytes() == unlocked.plaintext:
                # The sidecar is missing (a crash in the tiny window before it was
                # written, or it was deleted) but the working file is byte-identical
                # to the vault — there is nothing to recover and no conflict; adopt
                # it and re-stamp the sidecar on activation.
                return False
            raise OrphanConflictError(
                "A leftover working database from a different vault is present. "
                f"Move or remove {self.working_db_path} before opening this vault."
            )

        # No orphan: write the decrypted bytes out as the working file.
        self.working_db_path.write_bytes(unlocked.plaintext)
        return False

    def _checkpoint_working_db(self) -> None:
        """Fold all WAL frames back into the main file before reading it.

        Without this, committed rows still living in ``-wal`` would be lost when we
        read only the main database file to encrypt it. ``wal_checkpoint`` does not
        raise when it cannot complete — it returns a ``busy`` flag — so the result
        is inspected: a non-zero busy flag means another connection holds a lock
        and committed frames remain stranded in ``-wal``. That is refused (the
        caller keeps the working file) rather than silently losing those rows.

        Raises:
            VaultError: The checkpoint could not fully complete (database busy).
        """
        with connect(self.working_db_path) as conn:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        # Row is (busy, log_frames, checkpointed_frames); busy != 0 => incomplete.
        if row is not None and row[0] != 0:
            raise VaultError(
                "The database is still in use and could not be saved safely. Close "
                "any other operations and try again."
            )

    def _current_plaintext(self) -> bytes:
        """Checkpoint and read the current working database bytes."""
        self._checkpoint_working_db()
        return self.working_db_path.read_bytes()

    def _atomic_write_vault(self, data: bytes) -> None:
        """Write the vault atomically (tmp + fsync + replace), with retry.

        Writes to ``<vault>.tmp``, flushes and fsyncs it, then ``os.replace`` onto
        the vault path — atomic on Windows and POSIX for a same-directory rename.
        The replace is retried a few times because a cloud-sync client
        (OneDrive/Dropbox) may briefly hold the destination open. On persistent
        failure the original vault is left intact (never deleted) and the error is
        raised so the caller can keep the working file.

        Args:
            data: The complete vault bytes to write.

        Raises:
            VaultError: The vault could not be replaced after retries.
        """
        vault_path = self._vault_path
        vault_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = vault_path.with_name(vault_path.name + _TMP_SUFFIX)
        try:
            with tmp_path.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:  # e.g. disk full while staging the new vault.
            _logger.error("vault_tmp_write_failed", error_type=type(exc).__name__)
            raise VaultError(
                "Could not write the encrypted database (the disk may be full). "
                "Your data has NOT been lost — try closing again."
            ) from exc

        last_exc: OSError | None = None
        for attempt in range(_REPLACE_RETRIES):
            try:
                os.replace(tmp_path, vault_path)
                return
            except OSError as exc:  # e.g. sharing violation from a sync client.
                last_exc = exc
                time.sleep(_REPLACE_BACKOFF_SECONDS * (attempt + 1))

        # Give up: keep the original vault, leave the tmp for diagnosis, surface it.
        _logger.error("vault_write_failed", error_type=type(last_exc).__name__)
        raise VaultError(
            "Could not save the encrypted database (the file may be locked by "
            "another program such as a cloud-sync client). Your data has NOT been "
            "lost — try closing again."
        ) from last_exc

    def _verify_written_vault(self, expected_plaintext: bytes, dek: bytes) -> None:
        """Re-read the just-written vault and confirm it decrypts to the data.

        Belt-and-suspenders before destroying the only plaintext copy: read the
        vault back from disk and decrypt its body with the in-hand DEK (no Argon2
        pass). If the bytes on disk do not decrypt to what was written, the wipe is
        refused so the working file is preserved.

        Args:
            expected_plaintext: The database bytes that were just sealed.
            dek: The data-encryption key used to seal them.

        Raises:
            VaultError: The written vault did not read back correctly.
        """
        try:
            written = self._vault_path.read_bytes()
            if decrypt_with_dek(written, dek) != expected_plaintext:
                raise VaultError("verification mismatch")
        except (OSError, VaultError) as exc:
            _logger.error("vault_verify_failed", error_type=type(exc).__name__)
            raise VaultError(
                "The saved database could not be verified after writing, so the "
                "working copy was kept. Your data has NOT been lost."
            ) from exc

    def _verify_password(self, password: str, unlocked: UnlockedVault) -> None:
        """Confirm ``password`` matches the currently unlocked vault.

        Args:
            password: The password to check.
            unlocked: The current unlocked material.

        Raises:
            AuthenticationError: The password does not match.
        """
        header = unlocked.header
        kek = derive_kek(password, header.salt, header.params)
        # Raises AuthenticationError on mismatch; the returned DEK is discarded.
        unwrap_dek(header.wrapped_dek, header.dek_nonce, kek, header.salt, header.params)

    def _vaultid_path(self) -> Path:
        """Return the path of the working file's vault-id sidecar."""
        return self.working_db_path.with_name(self.working_db_path.name + _VAULTID_SUFFIX)

    def _write_vaultid(self) -> None:
        """Stamp the working file with the current vault id (for orphan binding)."""
        if self._unlocked is not None:
            self._vaultid_path().write_text(self._unlocked.header.vault_id, encoding="ascii")

    def _read_vaultid(self) -> str | None:
        """Return the working file's stamped vault id, or ``None`` if unavailable."""
        try:
            return self._vaultid_path().read_text(encoding="ascii").strip()
        except (FileNotFoundError, OSError):
            return None
