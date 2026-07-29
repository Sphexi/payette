"""Tests for ``src/payette/app.py`` entry-point helpers.

Focuses on :func:`payette.app._flush_std_streams`, the guard added so the hard
``os._exit`` in the entry block never raises in the windowed PyInstaller build —
where ``console=False`` leaves ``sys.stdout``/``sys.stderr`` as ``None``. A bare
``sys.stdout.flush()`` there raised ``AttributeError``, surfaced PyInstaller's
error dialog, and kept the process alive (the exact leak this guard removes).
"""

from __future__ import annotations

import io

import pytest

from payette import app


def test_flush_tolerates_none_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    # The windowed build leaves both streams as None; flushing must be a no-op,
    # not an AttributeError.
    monkeypatch.setattr(app.sys, "stdout", None)
    monkeypatch.setattr(app.sys, "stderr", None)
    app._flush_std_streams()  # must not raise


def test_flush_flushes_real_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    flushed: list[str] = []

    class _RecordingStream(io.StringIO):
        def __init__(self, name: str) -> None:
            super().__init__()
            self._name = name

        def flush(self) -> None:  # type: ignore[override]
            flushed.append(self._name)

    monkeypatch.setattr(app.sys, "stdout", _RecordingStream("out"))
    monkeypatch.setattr(app.sys, "stderr", _RecordingStream("err"))
    app._flush_std_streams()
    assert flushed == ["out", "err"]


def test_flush_tolerates_one_none_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    flushed: list[str] = []

    class _RecordingStream(io.StringIO):
        def flush(self) -> None:  # type: ignore[override]
            flushed.append("out")

    monkeypatch.setattr(app.sys, "stdout", _RecordingStream())
    monkeypatch.setattr(app.sys, "stderr", None)
    app._flush_std_streams()
    assert flushed == ["out"]
