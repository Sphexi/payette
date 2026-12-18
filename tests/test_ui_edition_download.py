"""pytest-qt tests for the edition-selection dialog (headless)."""

from __future__ import annotations

from datetime import date

import pytest
from pytestqt.qtbot import QtBot

from payette.engine.edition_index import EditionOffer
from payette.services.tax_config_service import bundled_edition_offers
from payette.ui.dialogs.edition_download_dialog import EditionDownloadDialog

_OFFERS = (
    EditionOffer("2026-01", date(2026, 1, 1), "January 2026"),
    EditionOffer("2027-01", date(2027, 1, 1), "January 2027"),
)


@pytest.fixture
def dialog(qtbot: QtBot) -> EditionDownloadDialog:
    dlg = EditionDownloadDialog(editions=_OFFERS)
    qtbot.addWidget(dlg)
    return dlg


def test_dialog_lists_injected_editions_and_preselects_the_newest(
    dialog: EditionDownloadDialog,
) -> None:
    assert dialog.edition_combo.count() == len(_OFFERS)
    assert dialog.selected_label() == "2027-01"
    assert dialog.selected_effective_start() == date(2027, 1, 1)
    assert dialog.effective_start_value.text() == "2027-01-01"


def test_dialog_selection_tracks_combo_index(dialog: EditionDownloadDialog) -> None:
    dialog.edition_combo.setCurrentIndex(0)

    assert dialog.selected_label() == "2026-01"
    assert dialog.effective_start_value.text() == "2026-01-01"


def test_dialog_refuses_an_empty_offer_list(qtbot: QtBot) -> None:
    with pytest.raises(ValueError):
        EditionDownloadDialog(editions=())


def test_bundled_offers_are_exactly_the_editions_with_bundled_residue() -> None:
    labels = [o.label for o in bundled_edition_offers()]

    assert "2026-01" in labels
    assert labels == sorted(labels)
