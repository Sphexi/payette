"""Tests for best-effort secure wiping of working files."""

from __future__ import annotations

from pathlib import Path

from payette.security.wipe import secure_wipe_file, secure_wipe_working_db


def test_secure_wipe_file_removes_the_file(tmp_path: Path) -> None:
    target = tmp_path / "plain.db"
    target.write_bytes(b"sensitive payroll bytes")
    secure_wipe_file(target)
    assert not target.exists()


def test_secure_wipe_file_on_missing_is_a_noop(tmp_path: Path) -> None:
    # Must not raise on a file that is not there.
    secure_wipe_file(tmp_path / "does-not-exist.db")


def test_secure_wipe_working_db_removes_sidecars(tmp_path: Path) -> None:
    db = tmp_path / "payette.db"
    db.write_bytes(b"main")
    wal = db.with_name("payette.db-wal")
    shm = db.with_name("payette.db-shm")
    journal = db.with_name("payette.db-journal")
    for sidecar in (wal, shm, journal):
        sidecar.write_bytes(b"sidecar")

    secure_wipe_working_db(db)

    assert not db.exists()
    assert not wal.exists()
    assert not shm.exists()
    assert not journal.exists()
