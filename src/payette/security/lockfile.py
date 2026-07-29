# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Single-instance advisory lock for an open vault.

Two Payette instances opening the same vault would each decrypt to the same
working file and clobber each other's data on close. This module provides an
OS-level advisory lock on a lock file: the lock is held for as long as the
process lives and is released automatically by the OS if the process dies, so a
crash never leaves a permanently stuck lock (unlike a plain "does the file exist"
sentinel).

The lock is keyed on the working directory, which is per-machine and per-user, so
it coordinates the two-local-instances case. It intentionally does **not** try to
coordinate across machines sharing a cloud-hosted vault — that is out of scope for
a single-operator desktop tool.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import TracebackType

from payette.security.errors import VaultBusyError

_LOCK_FILENAME = "payette.lock"


class SingleInstanceLock:
    """A best-effort, auto-releasing exclusive lock over a lock file."""

    def __init__(self, directory: Path) -> None:
        """Create (but do not yet acquire) a lock in ``directory``.

        Args:
            directory: The directory to place the lock file in (created on
                :meth:`acquire` if missing).
        """
        self._path = directory / _LOCK_FILENAME
        self._fd: int | None = None

    def acquire(self) -> None:
        """Acquire the exclusive lock, or raise if another instance holds it.

        Raises:
            VaultBusyError: Another process already holds the lock.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock_fd(fd)
        except OSError as exc:
            os.close(fd)
            raise VaultBusyError(
                "This database is already open in another Payette window."
            ) from exc
        self._fd = fd

    def release(self) -> None:
        """Release the lock and close the handle. Safe to call repeatedly."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock_fd(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


if sys.platform == "win32":  # pragma: no cover - platform-specific branch
    import msvcrt

    def _lock_fd(fd: int) -> None:
        """Take a non-blocking exclusive lock on ``fd`` (Windows)."""
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock_fd(fd: int) -> None:
        """Release the lock on ``fd`` (Windows)."""
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - platform-specific branch
    import fcntl

    def _lock_fd(fd: int) -> None:
        """Take a non-blocking exclusive lock on ``fd`` (POSIX)."""
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_fd(fd: int) -> None:
        """Release the lock on ``fd`` (POSIX)."""
        fcntl.flock(fd, fcntl.LOCK_UN)
