"""pytest-qt tests for the pay-schedule UI (headless).

Runs via ``QT_QPA_PLATFORM=offscreen`` (set in ``tests/conftest.py``). Drives the
Settings *Pay Schedule* editor (round-trip persistence, enabling/disabling) and
the *New Pay Run* dialog's schedule pre-fill / override / no-rule fallback.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QDialogButtonBox
from pytestqt.qtbot import QtBot

from payette.models.pay_schedule import (
    ORDINAL_LAST,
    RULE_NTH_WEEKDAY,
    RULE_WEEKDAY_ANCHOR,
    PaySchedule,
)
from payette.services.schedule_service import get_schedule, save_schedule
from payette.ui.dialogs import SettingsDialog
from payette.ui.dialogs.pay_run_dialog import PayRunDialog

MONDAY = 0
FRIDAY = 4


def _click_save(dialog: SettingsDialog) -> None:
    dialog._buttons.button(QDialogButtonBox.StandardButton.Save).click()


def _select_data(combo: object, value: object) -> None:
    index = combo.findData(value)  # type: ignore[attr-defined]
    assert index >= 0
    combo.setCurrentIndex(index)  # type: ignore[attr-defined]


class TestSettingsScheduleEditor:
    def test_enable_and_save_persists_rule(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        editor = dialog.schedule_tab.editor(12)
        editor.enabled_check.setChecked(True)
        _select_data(editor.rule_kind_combo, RULE_NTH_WEEKDAY)
        _select_data(editor.weekday_combo, MONDAY)
        _select_data(editor.ordinal_combo, 3)
        _click_save(dialog)

        stored = get_schedule(12, db_path=initialized_db)
        assert stored is not None
        assert stored.rule_kind == RULE_NTH_WEEKDAY
        assert stored.weekday == MONDAY
        assert stored.ordinal == 3

    def test_loads_existing_rule(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=52, rule_kind=RULE_WEEKDAY_ANCHOR, weekday=FRIDAY),
            db_path=initialized_db,
        )
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        editor = dialog.schedule_tab.editor(52)
        assert editor.enabled_check.isChecked()
        assert editor.rule_kind_combo.currentData() == RULE_WEEKDAY_ANCHOR
        assert editor.weekday_combo.currentData() == FRIDAY

    def test_disabling_deletes_rule(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        dialog.schedule_tab.editor(12).enabled_check.setChecked(False)
        _click_save(dialog)
        assert get_schedule(12, db_path=initialized_db) is None

    def test_last_ordinal_persists(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = SettingsDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        editor = dialog.schedule_tab.editor(12)
        editor.enabled_check.setChecked(True)
        _select_data(editor.rule_kind_combo, RULE_NTH_WEEKDAY)
        _select_data(editor.weekday_combo, FRIDAY)
        _select_data(editor.ordinal_combo, ORDINAL_LAST)
        _click_save(dialog)
        stored = get_schedule(12, db_path=initialized_db)
        assert stored is not None
        assert stored.ordinal == ORDINAL_LAST


class TestPayRunPreFill:
    def test_prefills_from_schedule(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _select_data(dialog.pay_period_combo, 12)  # monthly
        # A suggested pay date is filled (a real scheduled 3rd Monday), and the hint
        # marks it as editable/suggested.
        pay_date = dialog.pay_date_edit.date()
        assert pay_date.dayOfWeek() == 1  # Qt: Monday == 1
        assert "Suggested" in dialog.schedule_hint.text()
        # Period bounds are pre-filled too (not left at today's single date).
        assert dialog.period_start_edit.date() < dialog.pay_date_edit.date()

    def test_no_rule_falls_back_and_notes_it(self, qtbot: QtBot, initialized_db: Path) -> None:
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _select_data(dialog.pay_period_combo, 52)  # weekly, no rule seeded
        assert "No pay-schedule rule" in dialog.schedule_hint.text()
        assert dialog.pay_date_edit.date() == dialog.period_end_edit.date()

    def test_operator_can_override(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _select_data(dialog.pay_period_combo, 12)
        from PySide6.QtCore import QDate

        override = QDate(2026, 6, 5)
        dialog.pay_date_edit.setDate(override)
        assert dialog.pay_date_edit.date() == override

    def test_switching_frequency_updates_prefill(self, qtbot: QtBot, initialized_db: Path) -> None:
        save_schedule(
            PaySchedule(pay_period=12, rule_kind=RULE_NTH_WEEKDAY, weekday=MONDAY, ordinal=3),
            db_path=initialized_db,
        )
        dialog = PayRunDialog(db_path=initialized_db)
        qtbot.addWidget(dialog)
        _select_data(dialog.pay_period_combo, 12)
        assert "Suggested" in dialog.schedule_hint.text()
        # Switch to a frequency with no rule → fallback hint.
        _select_data(dialog.pay_period_combo, 52)
        assert "No pay-schedule rule" in dialog.schedule_hint.text()
