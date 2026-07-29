"""Tests for ``src/payette/ui/workers.py`` — cooperative cancellation.

The worker's success/error signalling is exercised indirectly by the other UI
suites; here we focus on the cancellation additions: the cancel flag, the injected
``cancel_requested`` predicate, and the rule that a *cancelled* worker stays
silent (never emits ``error``) even if its task raises while stopping.

Each :class:`Worker` is driven by calling ``run()`` directly on the test thread
rather than via ``QThreadPool``, so the signal connections fire synchronously and
no event loop is needed.
"""

from __future__ import annotations

from typing import Any

from payette.ui.workers import Worker


class TestCancelFlag:
    """``cancel()`` / ``is_cancelled()`` toggle a thread-safe flag."""

    def test_starts_not_cancelled(self) -> None:
        worker = Worker(lambda: None)
        assert worker.is_cancelled() is False

    def test_cancel_sets_flag(self) -> None:
        worker = Worker(lambda: None)
        worker.cancel()
        assert worker.is_cancelled() is True


class TestCancelInjection:
    """``report_cancel=True`` injects the ``cancel_requested`` predicate."""

    def test_predicate_injected_and_reflects_state(self) -> None:
        seen: dict[str, Any] = {}

        def task(*, cancel_requested: Any) -> str:
            seen["before"] = cancel_requested()
            return "ok"

        worker = Worker(task, report_cancel=True)
        worker.run()

        assert seen["before"] is False

    def test_no_injection_without_flag(self) -> None:
        # Without report_cancel the task must not receive the kwarg (it would be
        # an unexpected-keyword TypeError for a task that does not accept it).
        received: dict[str, Any] = {}

        def task(**kwargs: Any) -> None:
            received.update(kwargs)

        Worker(task).run()
        assert "cancel_requested" not in received

    def test_progress_and_cancel_inject_together(self) -> None:
        received: dict[str, Any] = {}

        def task(*, progress: Any, cancel_requested: Any) -> None:
            received["progress"] = callable(progress)
            received["cancel_requested"] = callable(cancel_requested)

        Worker(task, report_progress=True, report_cancel=True).run()
        assert received == {"progress": True, "cancel_requested": True}


class TestCancelledWorkerIsSilent:
    """A cancelled task that raises produces no ``error`` signal."""

    def test_error_suppressed_after_cancel(self) -> None:
        errors: list[str] = []
        finished: list[object] = []

        def task(*, cancel_requested: Any) -> None:
            raise RuntimeError("stopped mid-flight")

        worker = Worker(task, report_cancel=True)
        worker.signals.error.connect(errors.append)
        worker.signals.finished.connect(finished.append)
        worker.cancel()  # request cancel before running
        worker.run()

        assert errors == []
        assert finished == []

    def test_error_still_emitted_without_cancel(self) -> None:
        errors: list[str] = []

        def task() -> None:
            raise RuntimeError("real failure")

        worker = Worker(task)
        worker.signals.error.connect(errors.append)
        worker.run()

        assert errors == ["real failure"]

    def test_success_still_emits_finished(self) -> None:
        finished: list[object] = []
        worker = Worker(lambda: 42)
        worker.signals.finished.connect(finished.append)
        worker.run()
        assert finished == [42]
