"""pytest-qt tests for the tax-config UI.

Covers, headless (``QT_QPA_PLATFORM=offscreen``), the three operator-facing flows
added to the main window: importing a tax-config file, the download overwrite
prompt for an already-installed edition, and the on-unlock offer to register CRA
data that is on disk but not registered in the just-opened vault.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QFileDialog, QMessageBox
from pytestqt.qtbot import QtBot

from payette.db import gate
from payette.engine.editions import Edition, get_edition
from payette.engine.tax_config import (
    TAX_CONFIG_FILENAME,
    assemble_tax_config,
    load_residue,
    write_tax_config,
)
from payette.engine.vendor.payroll_calc.data.schema import CraData
from payette.paths import AppPaths, ensure_app_dirs
from payette.security import VaultSession
from payette.security.config_signing import STATUS_VERIFIED, signature_path_for
from payette.services.tax_config_service import ImportResult, register_from_disk
from payette.ui import main_window as mw
from payette.ui.main_window import MainWindow

_RESIDUE_2026_01 = load_residue("2026-01")

_PASSWORD = "a strong enough passphrase"


@pytest.fixture
def unlocked(app_paths: AppPaths, qtbot: QtBot) -> Iterator[tuple[MainWindow, AppPaths]]:
    """A MainWindow over a freshly created, unlocked vault (isolated paths)."""
    ensure_app_dirs(app_paths)
    gate.enable()
    session = VaultSession(app_paths)
    session.create(_PASSWORD)  # creates the vault and leaves it unlocked
    window = MainWindow(session)
    qtbot.addWidget(window)
    try:
        yield window, app_paths
    finally:
        if session.is_unlocked():
            session.close()
        gate.clear_active_database()
        gate.disable()


def _write_config_on_disk(
    cra_data_dir: Path, label: str, *, effective_start: date, with_csv: bool = True
) -> Path:
    """Write an edition directory with a tax_config.json (and optionally a CSV)."""
    edition_dir = cra_data_dir / label
    edition_dir.mkdir(parents=True, exist_ok=True)
    config = assemble_tax_config(
        CraData(), residue=_RESIDUE_2026_01, label=label, effective_start=effective_start
    )
    write_tax_config(config, edition_dir / TAX_CONFIG_FILENAME)
    if with_csv:
        (edition_dir / "ei-01-26e.csv").write_bytes(b"placeholder")
    return edition_dir


class _FakeDownloadDialog:
    """Stand-in for EditionDownloadDialog returning a fixed selection."""

    def __init__(self, label: str, effective_start: date) -> None:
        self._label = label
        self._effective_start = effective_start

    def exec(self) -> int:
        from PySide6.QtWidgets import QDialog

        return int(QDialog.DialogCode.Accepted)

    def selected_label(self) -> str:
        return self._label

    def selected_effective_start(self) -> date:
        return self._effective_start


# ── Import tax-config file ───────────────────────────────────────────────


def test_import_action_registers_and_warns_on_missing_data(
    unlocked: tuple[MainWindow, AppPaths],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Importing a config registers it and warns about missing edition data."""
    window, paths = unlocked
    # An (almost) empty CraData is registrable but incomplete → the engine would
    # fail on a pay run, so the import warns and lists what is missing.
    src = tmp_path / "2026-07.json"
    write_tax_config(
        assemble_tax_config(
            CraData(), residue=_RESIDUE_2026_01, label="2026-07", effective_start=date(2026, 7, 1)
        ),
        src,
    )

    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(src), ""))
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(str(a[2])))
    )

    window._import_tax_config_action.trigger()

    assert get_edition("2026-07") is not None
    assert (paths.cra_data_dir / "2026-07" / TAX_CONFIG_FILENAME).is_file()
    assert warnings and "missing data" in warnings[0]
    assert "federal income-tax brackets" in warnings[0]
    # An unsigned import is explicitly badged unofficial/unverified.
    assert "unofficial/unverified" in warnings[0]
    assert "responsible" in warnings[0]


def test_import_with_verified_signature_reports_verified(
    unlocked: tuple[MainWindow, AppPaths],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verified import's completion dialog says so, mirroring the fetch path."""
    window, _paths = unlocked
    src = tmp_path / "tax_config.json"
    src.write_text("{}", encoding="utf-8")  # never parsed — service is stubbed

    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(src), ""))
    )
    monkeypatch.setattr(mw, "read_config_file", lambda path: SimpleNamespace(label="2026-01"))
    result = ImportResult(
        edition=Edition(id=1, label="2026-01", effective_start=date(2026, 1, 1)),
        label="2026-01",
        has_csvs=False,
        problems=(),
        replaced=False,
        signature_status=STATUS_VERIFIED,
    )
    monkeypatch.setattr(mw, "import_config_file", lambda *a, **k: result)
    infos: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "information", staticmethod(lambda *a, **k: infos.append(str(a[2])))
    )

    window._import_tax_config_action.trigger()

    assert infos and "(signature verified)" in infos[0]
    assert "unofficial" not in infos[0]


def test_import_with_invalid_signature_shows_refusal_and_registers_nothing(
    unlocked: tuple[MainWindow, AppPaths],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present-but-invalid .sig surfaces as an error dialog; nothing is imported."""
    window, paths = unlocked
    src = tmp_path / "2026-07.json"
    write_tax_config(
        assemble_tax_config(
            CraData(), residue=_RESIDUE_2026_01, label="2026-07", effective_start=date(2026, 7, 1)
        ),
        src,
    )
    # A sibling signature that cannot verify against the bundled key (tampered).
    signature_path_for(src).write_bytes(b"\x00" * 64)

    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(src), ""))
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda *a, **k: warnings.append(str(a[2])))
    )

    window._import_tax_config_action.trigger()

    assert warnings and "does not verify" in warnings[0]
    assert get_edition("2026-07") is None
    assert not (paths.cra_data_dir / "2026-07").exists()


def test_import_cancelled_when_no_file_chosen(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dismissing the file picker imports nothing."""
    window, _paths = unlocked
    monkeypatch.setattr(QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: ("", "")))
    called: list[object] = []
    monkeypatch.setattr(mw, "import_config_file", lambda *a, **k: called.append(a))

    window._import_tax_config_action.trigger()

    assert called == []
    assert "cancelled" in window.statusBar().currentMessage().lower()


# ── On-unlock offer to register on-disk editions ─────────────────────────


def test_offer_registers_unregistered_on_disk_editions(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The on-unlock prompt registers CRA data found on disk but not in the vault."""
    window, paths = unlocked
    _write_config_on_disk(paths.cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))
    assert get_edition("2026-01") is None  # not registered in this fresh vault

    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    )
    window._offer_unregistered_editions()

    assert get_edition("2026-01") is not None


def test_offer_declined_registers_nothing(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declining the on-unlock prompt leaves the edition unregistered."""
    window, paths = unlocked
    _write_config_on_disk(paths.cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
    )
    window._offer_unregistered_editions()
    assert get_edition("2026-01") is None


# ── Download overwrite prompt ────────────────────────────────────────────


def test_download_of_registered_edition_offers_overwrite(
    unlocked: tuple[MainWindow, AppPaths], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Downloading an already-registered edition prompts, then dispatches overwrite."""
    window, paths = unlocked
    _write_config_on_disk(paths.cra_data_dir, "2026-01", effective_start=date(2026, 1, 1))
    register_from_disk("2026-01")  # now registered in this vault
    assert get_edition("2026-01") is not None

    monkeypatch.setattr(
        mw,
        "EditionDownloadDialog",
        lambda **_k: _FakeDownloadDialog("2026-01", date(2026, 1, 1)),
    )
    monkeypatch.setattr(
        QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    )
    dispatched: list[tuple[str, date, bool]] = []
    monkeypatch.setattr(
        window,
        "_start_edition_download",
        lambda label, eff, *, overwrite=False: dispatched.append((label, eff, overwrite)),
    )

    window._download_cra_action.trigger()

    assert dispatched == [("2026-01", date(2026, 1, 1), True)]
