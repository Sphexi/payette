# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Reusable QThreadPool worker wrapper for long-running tasks.

Payette is synchronous by default: a click triggers work inline and the UI
updates. The few genuinely slow tasks — CRA data
download, PDF/report/file generation — must instead run **off the GUI thread**
so the main window stays responsive. This module provides a small, generic
:class:`Worker` that runs any callable on a :class:`~PySide6.QtCore.QThreadPool`
thread and reports back to the GUI thread through Qt signals.

Usage
-----
Wrap a callable, connect its signals, and hand it to the shared thread pool::

    worker = Worker(download_edition, "2026-01", effective_start, progress=cb)
    worker.signals.finished.connect(self._on_done)
    worker.signals.error.connect(self._on_error)
    QThreadPool.globalInstance().start(worker)

The wrapped callable runs on a pool thread; ``finished``/``error`` are delivered
back on the GUI thread by Qt's queued-connection machinery, so slots may safely
touch widgets. Keep the callable itself free of Qt-widget access.

Progress reporting
------------------
A task that wants to report progress accepts a ``progress`` keyword argument — a
callable taking an ``int`` percentage. Pass ``Worker(..., report_progress=True)``
and the worker injects :attr:`WorkerSignals.progress`'s ``emit`` as that
argument, so progress updates arrive on the GUI thread like the other signals.

Cooperative cancellation
------------------------
A long task can be asked to stop early — chiefly at shutdown, so the app tears
down promptly instead of running a CRA download to completion after the window
is gone. Pass ``Worker(..., report_cancel=True)`` and the worker
injects its :meth:`Worker.is_cancelled` predicate as the ``cancel_requested``
keyword argument; the task polls it at natural checkpoints (e.g. between files)
and returns/raises promptly when it becomes true. Call :meth:`Worker.cancel`
from the GUI thread to request cancellation. A worker that raises *after* being
cancelled is treated as cancelled — it stays silent (no ``error`` signal), since
the requesting code is already tearing the UI down.
"""

from __future__ import annotations

import threading
import warnings
from collections.abc import Callable, Iterable
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Signal

from payette.logging import get_logger

_logger = get_logger("payette.ui.workers")

# Keyword argument name through which a task receives the progress callback.
_PROGRESS_KWARG = "progress"

# Keyword argument name through which a task receives the cancellation predicate.
_CANCEL_KWARG = "cancel_requested"


class WorkerSignals(QObject):
    """Qt signals emitted by a :class:`Worker`, delivered on the GUI thread.

    A :class:`~PySide6.QtCore.QRunnable` cannot itself carry signals, so a
    :class:`Worker` owns one of these. Connections made from the GUI thread are
    delivered there via Qt's queued connections, so connected slots may safely
    update widgets.

    Attributes:
        finished: Emitted with the task's return value (as ``object``) when the
            task completes successfully.
        error: Emitted with a human-readable error message (``str``) when the
            task raises. Exactly one of ``finished``/``error`` fires per run.
        progress: Emitted with an integer percentage (0-100) for tasks that
            report progress. Never fires for tasks that do not.
    """

    finished = Signal(object)
    error = Signal(str)
    progress = Signal(int)


class Worker(QRunnable):
    """Run a callable on a QThreadPool thread, reporting via Qt signals.

    The wrapped callable is executed on a pool thread when this runnable is
    started. On success its return value is emitted on
    :attr:`WorkerSignals.finished`; on any exception the error message is emitted
    on :attr:`WorkerSignals.error` (and logged) instead — an exception never
    escapes the worker to crash the pool thread.

    Attributes:
        signals: The :class:`WorkerSignals` this worker emits on. Connect to
            these before starting the worker.
    """

    def __init__(
        self,
        fn: Callable[..., Any],
        /,
        *args: Any,
        report_progress: bool = False,
        report_cancel: bool = False,
        **kwargs: Any,
    ) -> None:
        """Wrap ``fn`` and its arguments for later execution on a pool thread.

        Args:
            fn: The callable to run off the GUI thread. Must not touch Qt
                widgets — it runs on a worker thread.
            *args: Positional arguments passed to ``fn`` when it runs.
            report_progress: When ``True``, the worker passes its
                :attr:`WorkerSignals.progress` ``emit`` to ``fn`` as the
                ``progress`` keyword argument, so ``fn`` can report an integer
                percentage. ``fn`` must accept a ``progress`` keyword argument.
            report_cancel: When ``True``, the worker passes its
                :meth:`is_cancelled` predicate to ``fn`` as the
                ``cancel_requested`` keyword argument, so ``fn`` can poll for a
                cancellation request and stop early. ``fn`` must accept a
                ``cancel_requested`` keyword argument.
            **kwargs: Keyword arguments passed to ``fn`` when it runs.
        """
        super().__init__()
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._report_progress = report_progress
        self._report_cancel = report_cancel
        # Set from the GUI thread by cancel(); read from the worker thread via
        # is_cancelled(). threading.Event is safe to touch from either thread.
        self._cancel_event = threading.Event()
        self.signals = WorkerSignals()

    def cancel(self) -> None:
        """Request cooperative cancellation of the wrapped task.

        Safe to call from the GUI thread while the task runs on a pool thread.
        Only tasks that poll the injected ``cancel_requested`` predicate (see
        ``report_cancel``) stop early; a task that ignores it runs to completion,
        but a cancelled worker never emits ``error`` even if it then raises.
        """
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        """Return whether cancellation has been requested via :meth:`cancel`."""
        return self._cancel_event.is_set()

    def run(self) -> None:
        """Execute the wrapped callable, emitting a result or error signal.

        Called by the thread pool on a worker thread. Catches every exception so
        a failing task surfaces via :attr:`WorkerSignals.error` (and the log)
        rather than tearing down the pool thread. If cancellation was requested,
        a raised exception is treated as the task stopping early and stays silent
        (no ``error`` signal), since the caller is already tearing down the UI.
        """
        kwargs = dict(self._kwargs)
        if self._report_progress:
            kwargs[_PROGRESS_KWARG] = self.signals.progress.emit
        if self._report_cancel:
            kwargs[_CANCEL_KWARG] = self.is_cancelled

        # Deliberately catch-all: a worker reports failure via the error signal
        # and must never let an exception tear down the pool thread.
        try:
            result = self._fn(*self._args, **kwargs)
        except Exception as exc:
            if self._cancel_event.is_set():
                # Cancelled: the caller is shutting down and no longer wants a
                # result or an error dialog. Log quietly and drop the exception.
                _logger.info("worker_task_cancelled", error=str(exc))
                return
            _logger.error("worker_task_failed", error=str(exc), exc_info=True)
            self.signals.error.emit(str(exc))
        else:
            self.signals.finished.emit(result)


def cancel_workers(workers: Iterable[Worker]) -> None:
    """Cancel workers and detach their signals so a late result can't reach a dead receiver.

    Used when a modeless workspace panel closes: the panel widget is
    about to be destroyed, but a generation/export task it started may still be
    running on a pool thread and would otherwise deliver ``finished``/``error`` to
    the deleted panel's slots. For each worker this requests cooperative
    cancellation (so a task that polls ``cancel_requested`` stops early and a
    task that then raises stays silent) and disconnects **all** of its signals, so
    a result that still arrives is simply dropped. The pool thread itself is
    drained at shutdown (:meth:`payette.ui.main_window.MainWindow.shutdown`).

    Safe to call from the GUI thread; disconnecting a signal with no connections
    is tolerated.

    Args:
        workers: The in-flight workers to cancel and detach.
    """
    for worker in list(workers):
        worker.cancel()
        for signal in (worker.signals.finished, worker.signals.error, worker.signals.progress):
            try:
                # Disconnecting a signal with no connections (e.g. ``progress`` on a
                # task that never reported progress) raises a libpyside
                # RuntimeWarning rather than an exception; suppress it so tearing a
                # panel down is silent.
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    signal.disconnect()
            except (RuntimeError, TypeError):
                # No connections on this signal — nothing to detach.
                pass
