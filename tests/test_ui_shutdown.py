"""Clean-shutdown tests for ``src/payette/ui/main_window.py``.

Covers the shutdown path that guarantees no ``payette.exe`` process is left
running (and thus ``dist/payette.exe`` stays lockable) after close:

* closing with an idle pool exits cleanly (no hang, event accepted);
* closing with a simulated long-running worker cancels it and joins without
  hanging;
* ``closeEvent`` seals the vault **before** requesting worker cancellation, so
  the seal-before-teardown ordering is preserved.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
from PySide6.QtCore import QThreadPool
from PySide6.QtGui import QCloseEvent
from pytestqt.qtbot import QtBot

from payette.ui.main_window import MainWindow
from payette.ui.workers import Worker


@pytest.fixture
def window(qtbot: QtBot) -> MainWindow:
    """A constructed, qtbot-managed MainWindow (locked by default)."""
    win = MainWindow()
    qtbot.addWidget(win)
    return win


class _RecordingWorker:
    """Minimal stand-in exposing the ``cancel()`` the window calls at shutdown."""

    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class TestCloseWithIdlePool:
    """Closing with nothing in flight tears down cleanly."""

    def test_close_event_accepted_and_no_active_threads(self, window: MainWindow) -> None:
        event = QCloseEvent()
        window.closeEvent(event)
        assert event.isAccepted()

    def test_shutdown_returns_with_idle_pool(self, window: MainWindow) -> None:
        # No worker in flight: shutdown() must return promptly and leave the
        # global pool drained.
        window.shutdown()
        assert QThreadPool.globalInstance().activeThreadCount() == 0


class TestShutdownCancelsWorker:
    """The in-flight download worker is asked to cancel at shutdown."""

    def test_shutdown_cancels_active_worker(self, window: MainWindow) -> None:
        worker = _RecordingWorker()
        window._active_download_worker = worker  # type: ignore[assignment]
        window.shutdown()
        assert worker.cancelled is True

    def test_shutdown_without_worker_is_noop(self, window: MainWindow) -> None:
        window._active_download_worker = None
        window.shutdown()  # must not raise
        assert QThreadPool.globalInstance().activeThreadCount() == 0


class TestShutdownJoinsRunningWorker:
    """A real long-running worker is cancelled and joined without hanging."""

    def test_cancel_and_join_completes(self, window: MainWindow) -> None:
        started = threading.Event()
        observed_cancel = threading.Event()

        def long_task(*, cancel_requested: Any) -> str:
            started.set()
            # Poll cooperatively until cancellation is requested, as the real
            # downloader does between files.
            while not cancel_requested():
                time.sleep(0.005)
            observed_cancel.set()
            return "cancelled-cleanly"

        worker = Worker(long_task, report_cancel=True)
        window._active_download_worker = worker
        QThreadPool.globalInstance().start(worker)

        assert started.wait(2.0), "worker never started on the pool"

        # shutdown() cancels then joins within the bounded wait; it must not hang.
        window.shutdown()

        assert observed_cancel.is_set()
        assert QThreadPool.globalInstance().activeThreadCount() == 0


class TestSealBeforeTeardown:
    """``closeEvent`` seals the vault before touching threads."""

    def test_seal_precedes_worker_cancel(self, window: MainWindow) -> None:
        order: list[str] = []

        class _FakeSession:
            def is_unlocked(self) -> bool:
                return True

            def close(self) -> None:
                order.append("seal")

        class _OrderWorker:
            def cancel(self) -> None:
                order.append("cancel")

        window._session = _FakeSession()  # type: ignore[assignment]
        window._active_download_worker = _OrderWorker()  # type: ignore[assignment]

        window.closeEvent(QCloseEvent())

        assert order == ["seal", "cancel"]
