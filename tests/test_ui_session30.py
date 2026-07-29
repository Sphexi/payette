"""pytest-qt tests for the UI review & fixes pass (punch-list).

Runs headless via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``).
Covers the four presentation-layer fixes, each an invariant raised while
walking the finished UI:

1. **Modal width** — grouped scroll-form dialogs (employer, employee) are at least
   as wide as their widest field, so a horizontal scrollbar is never needed.
2. **Mnemonic ampersands** — group-box titles show a literal ``&`` (escaped
   ``&&``) instead of underlining the next character as a Qt accelerator.
3. **Dropdown labels** — combos show proper-cased text while the stored internal
   value is unchanged (money/serialization paths untouched).
4. **Wide data tables** (year-end T4, T4A) — headers are left-aligned and the
   columns are operator-resizable (interactive), not squeezed and locked.

These are screen-only checks: no money value, stored code, or output is asserted
to change — only the presentation of the widgets.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QGroupBox, QHeaderView, QTableView
from pytestqt.qtbot import QtBot

from payette.ui.dialogs import EmployeeDialog, EmployerDialog, SettingsDialog
from payette.ui.panels.payruns_panel import PayRunsPanel
from payette.ui.panels.roster_panel import EmployeeRosterPanel
from payette.ui.views import EmployeeListDialog, T4AView, YearEndView
from payette.ui.views.reports import CostOfLabourReportDialog, RosterReportDialog

TAX_YEAR = 2025


def _has_stray_mnemonic(title: str) -> bool:
    """True if a title has a lone ``&`` Qt would read as a mnemonic marker.

    A literal ampersand must be escaped as ``&&``; removing every escaped pair
    should leave no stray ``&`` behind.
    """
    return "&" in title.replace("&&", "")


def _combo_pairs(combo: QComboBox) -> list[tuple[str, object]]:
    """Return the combo's ``(display text, stored data)`` items in order."""
    return [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())]


# --- Item 1: no horizontal scroll in grouped scroll-form dialogs --------------


def test_employer_dialog_fits_without_horizontal_scroll(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = EmployerDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    content = dialog._scroll.widget()
    assert content is not None
    # The scroll area is at least as wide as its content, so no horizontal
    # scrollbar is ever needed; the modal opens at least that wide.
    assert dialog._scroll.minimumWidth() >= content.sizeHint().width()
    assert dialog.width() >= content.sizeHint().width()


def test_employee_dialog_fits_without_horizontal_scroll(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = EmployeeDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    content = dialog._scroll.widget()
    assert content is not None
    assert dialog._scroll.minimumWidth() >= content.sizeHint().width()
    assert dialog.width() >= content.sizeHint().width()


# --- Item 2: group-box titles show a literal ampersand (no stray mnemonic) ----


def test_employer_group_titles_have_no_stray_mnemonic(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = EmployerDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    titles = [group.title() for group in dialog.findChildren(QGroupBox)]
    assert "Identity && Remittance" in titles
    assert all(not _has_stray_mnemonic(title) for title in titles)


def test_employee_group_titles_have_no_stray_mnemonic(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = EmployeeDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    titles = [group.title() for group in dialog.findChildren(QGroupBox)]
    assert "Address && Contact" in titles
    assert "Payment && Banking" in titles
    assert all(not _has_stray_mnemonic(title) for title in titles)


# --- Item 3: proper-cased dropdown labels, unchanged stored values ------------


def test_employee_combo_labels_are_proper_cased(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = EmployeeDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    # Display text is proper-cased ("EFT" stays an acronym); stored data unchanged.
    assert _combo_pairs(dialog.pay_type_combo) == [("Salary", "salary"), ("Hourly", "hourly")]
    assert _combo_pairs(dialog.status_combo) == [("Active", "active"), ("Terminated", "terminated")]
    assert _combo_pairs(dialog.payment_method_combo) == [("Cheque", "cheque"), ("EFT", "eft")]


def test_settings_combo_labels_are_proper_cased(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = SettingsDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    payment = dialog.payment_default_combo
    # No shown label is a bare lowercase code; the stored data still is.
    assert all(payment.itemText(i)[0].isupper() for i in range(payment.count()))
    assert payment.itemText(payment.findData("eft")) == "EFT"
    assert payment.currentData() == "ask"  # default stored value unchanged
    bank = dialog.default_bank_format_combo
    assert bank.itemText(bank.findData("cpa005")).startswith("CPA-005")


def test_roster_status_combo_labels_are_proper_cased(qtbot: QtBot, initialized_db: Path) -> None:
    dialog = RosterReportDialog(db_path=initialized_db)
    qtbot.addWidget(dialog)
    # Shown "All/Active/Terminated"; the stored filter value the report reads is
    # still lowercase, so the report service is unaffected.
    assert _combo_pairs(dialog._status_combo) == [
        ("All", "all"),
        ("Active", "active"),
        ("Terminated", "terminated"),
    ]


# --- Item 4 (+ follow-up): every table has left-aligned, resizable columns -----


def _assert_columns_resizable(table: QTableView) -> None:
    """The house rule: columns are interactive and left-aligned."""
    header = table.horizontalHeader()
    # Left-aligned so a narrow column shows the START of its label, not a clipped
    # centre; interactive so the operator can drag any column edge.
    assert header.defaultAlignment() == (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    assert header.sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive


def test_yearend_table_headers_left_aligned_and_resizable(
    qtbot: QtBot, initialized_db: Path
) -> None:
    view = YearEndView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    _assert_columns_resizable(view.table)
    # A wide box grid scrolls rather than stretching its last column.
    assert not view.table.horizontalHeader().stretchLastSection()


def test_t4a_table_headers_left_aligned_and_resizable(qtbot: QtBot, initialized_db: Path) -> None:
    view = T4AView(tax_year=TAX_YEAR, db_path=initialized_db)
    qtbot.addWidget(view)
    _assert_columns_resizable(view.table)
    assert not view.table.horizontalHeader().stretchLastSection()


def test_report_table_columns_resizable(qtbot: QtBot, initialized_db: Path) -> None:
    # Example: the cost-of-labour report's money columns must be draggable,
    # not locked snug to "0.00". The roster report shares the same report base.
    for dialog in (
        CostOfLabourReportDialog(db_path=initialized_db),
        RosterReportDialog(db_path=initialized_db),
    ):
        qtbot.addWidget(dialog)
        _assert_columns_resizable(dialog.table)


def test_list_and_panel_tables_resizable(qtbot: QtBot, initialized_db: Path) -> None:
    for widget in (
        EmployeeListDialog(db_path=initialized_db),
        EmployeeRosterPanel(db_path=initialized_db),
        PayRunsPanel(db_path=initialized_db),
    ):
        qtbot.addWidget(widget)
        _assert_columns_resizable(widget.table)
