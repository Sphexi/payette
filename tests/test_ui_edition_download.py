"""pytest-qt tests for the CRA edition-download dialog.

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Verifies the dialog only offers editions the bundled manifest can serve and
reports the selected label + fixed effective-start correctly.
"""

from __future__ import annotations

from datetime import date

import pytest
from pytestqt.qtbot import QtBot

from payette.ui.dialogs.edition_download_dialog import (
    AVAILABLE_EDITIONS,
    EditionDownloadDialog,
)


@pytest.fixture
def dialog(qtbot: QtBot) -> EditionDownloadDialog:
    dlg = EditionDownloadDialog()
    qtbot.addWidget(dlg)
    return dlg


def test_combo_lists_every_available_edition(dialog: EditionDownloadDialog) -> None:
    assert dialog.edition_combo.count() == len(AVAILABLE_EDITIONS)
    for row, (_label, _eff, description) in enumerate(AVAILABLE_EDITIONS):
        assert dialog.edition_combo.itemText(row) == description


def test_only_current_january_2026_edition_is_offered(dialog: EditionDownloadDialog) -> None:
    # The shipped manifest targets the January 2026 (`-01-26e`) filenames only, so
    # offering another edition would download mis-labelled data. Guard that.
    labels = [label for label, _eff, _desc in AVAILABLE_EDITIONS]
    assert labels == ["2026-01"]


def test_selected_label_and_effective_start_match_first_edition(
    dialog: EditionDownloadDialog,
) -> None:
    assert dialog.selected_label() == "2026-01"
    assert dialog.selected_effective_start() == date(2026, 1, 1)


def test_effective_start_label_reflects_selection(dialog: EditionDownloadDialog) -> None:
    dialog.edition_combo.setCurrentIndex(0)
    assert dialog.effective_start_value.text() == "2026-01-01"


def test_selection_tracks_combo_index(dialog: EditionDownloadDialog) -> None:
    # With more than one edition, the accessors must follow the combo. Assert the
    # mapping holds for whatever index is current (robust as AVAILABLE_EDITIONS grows).
    for row, (label, eff, _desc) in enumerate(AVAILABLE_EDITIONS):
        dialog.edition_combo.setCurrentIndex(row)
        assert dialog.selected_label() == label
        assert dialog.selected_effective_start() == eff
        assert dialog.effective_start_value.text() == eff.isoformat()
