"""pytest-qt tests for the repo tax-config fetch UI.

Covers, headless, the *Tools → Update Tax Configuration from Repo…* flow: the
overwrite reconcile, the worker dispatch, and the verified/refused result
surfacing. The actual signature verification is unit-tested in
``tests/test_tax_config_fetch.py``; here the service call is stubbed so the tests
exercise only the window wiring.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog, QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import gate
from payette.engine.editions import Edition, get_edition
from payette.engine.tax_config import TAX_CONFIG_FILENAME, assemble_tax_config, write_tax_config
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.paths import AppPaths, ensure_app_dirs
from payette.security import VaultSession
from payette.services.tax_config_service import (
    ConfigVerificationError,
    ImportResult,
    register_from_disk,
)
from payette.ui import main_window as mw
from payette.ui.main_window import MainWindow

_PASSWORD = "a strong enough passphrase"


@pytest.fixture
def unlocked(app_paths: AppPaths, qtbot: QtBot) -> Iterator[tuple[MainWindow, AppPaths]]:
    ensure_app_dirs(app_paths)
    gate.enable()
    session = VaultSession(app_paths)
    session.create(_PASSWORD)
    window = MainWindow(session)
    qtbot.addWidget(window)
    try:
        yield window, app_paths
    finally:
        if session.is_unlocked():
            session.close()
        gate.clear_active_database()
        gate.disable()


class _FakeDialog:
    """Stand-in for EditionDownloadDialog accepting the Update-from-Repo kwargs."""

    def __init__(self, label: str, **_kwargs: object) -> None:
        self._label = label

    def exec(self) -> int:
        return int(QDialog.DialogCode.Accepted)

    def selected_label(self) -> str:
        return self._label


def _write_config_on_disk(cra_data_dir: Path, label: str, effective_start: date) -> None:
    edition_dir = cra_data_dir / label
    edition_dir.mkdir(parents=True, exist_ok=True)
    write_tax_config(
        assemble_tax_config(CraData(), label=label, effective_start=effective_start),
        edition_dir / TAX_CONFIG_FILENAME,
    )


def _import_result(label: str) -> ImportResult:
    edition = Edition(
        id=1,
        label=label,
        effective_start=date(2026, 1, 1),
        source_checksum=None,
        downloaded_at=None,
    )
    return ImportResult(
        edition=edition,
        label=label,
        has_csvs=False,
        problems=(),
        replaced=False,
        signature_status="verified",
    )


def test_update_fresh_dispatches_fetch(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh edition dispatches a fetch with allow_replace=False."""
    window, _paths = unlocked
    monkeypatch.setattr(mw, "EditionDownloadDialog", lambda **k: _FakeDialog("2026-01", **k))
    dispatched: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        window,
        "_start_config_fetch",
        lambda label, *, allow_replace: dispatched.append((label, allow_replace)),
    )
    window._update_tax_config_action.trigger()
    assert dispatched == [("2026-01", False)]


def test_update_existing_prompts_then_dispatches_replace(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installed edition prompts, then dispatches with allow_replace=True."""
    window, paths = unlocked
    _write_config_on_disk(paths.cra_data_dir, "2026-01", date(2026, 1, 1))
    register_from_disk("2026-01")
    assert get_edition("2026-01") is not None

    monkeypatch.setattr(mw, "EditionDownloadDialog", lambda **k: _FakeDialog("2026-01", **k))
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    )
    dispatched: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        window,
        "_start_config_fetch",
        lambda label, *, allow_replace: dispatched.append((label, allow_replace)),
    )
    window._update_tax_config_action.trigger()
    assert dispatched == [("2026-01", True)]


def test_fetch_worker_success_reports_verified(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch, qtbot: QtBot
) -> None:
    """A successful fetch surfaces a 'signature verified' confirmation."""
    window, _paths = unlocked
    monkeypatch.setattr(
        mw, "fetch_config_from_repo", lambda label, *, allow_replace: _import_result(label)
    )
    infos: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: infos.append(str(a[2])))
    )
    window._start_config_fetch("2026-01", allow_replace=False)
    qtbot.waitUntil(lambda: bool(infos), timeout=3000)
    assert "verified" in infos[0]


def test_fetch_worker_refusal_reports_warning(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch, qtbot: QtBot
) -> None:
    """A refused (tampered/unsigned) fetch surfaces the refusal as a warning."""
    window, _paths = unlocked

    def _boom(label: str, *, allow_replace: bool) -> ImportResult:
        raise ConfigVerificationError("failed signature verification")

    monkeypatch.setattr(mw, "fetch_config_from_repo", _boom)
    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(str(a[2])))
    )
    window._start_config_fetch("2026-01", allow_replace=False)
    qtbot.waitUntil(lambda: bool(warnings), timeout=3000)
    assert "signature verification" in warnings[0]
