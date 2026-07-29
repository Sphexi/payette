# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Settings *Pay Schedule* tab.

A per-pay-frequency editor for the pay-schedule rules that pre-fill the *New Pay
Run* dialog. The tab holds a frequency selector and four stacked
:class:`FrequencyScheduleEditor` widgets (weekly / biweekly / semi-monthly /
monthly), each exposing the anchor fields relevant to its one valid rule kind (or
two, for monthly). Loading and saving are driven by :class:`PayScheduleTab`,
which the enclosing :class:`~payette.ui.dialogs.settings_dialog.SettingsDialog`
calls from its own load / Save.

Thin UI: the widgets collect field values, build a validated
:class:`~payette.models.pay_schedule.PaySchedule`, and persist through
:mod:`payette.services.schedule_service`. All date arithmetic lives elsewhere
(:mod:`payette.schedule`); nothing here computes a pay date.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from PySide6.QtCore import QDate
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFormLayout,
    QLabel,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from payette.models.pay_schedule import (
    DOM_LAST_BUSINESS_DAY,
    DOM_LAST_DAY,
    ORDINAL_LAST,
    PERIOD_CALENDAR_MONTH,
    PERIOD_ENDS_ON_PAY_DATE,
    PERIOD_PRIOR,
    RULE_ANCHOR_CYCLE,
    RULE_DAY_OF_MONTH,
    RULE_KINDS_BY_PERIOD,
    RULE_NTH_WEEKDAY,
    RULE_TWO_DAYS,
    RULE_WEEKDAY_ANCHOR,
    WEEKDAY_NAMES,
    PaySchedule,
)
from payette.services import delete_schedule, list_schedules, save_schedule
from payette.ui import help_text
from payette.ui.theme import mark_hint_label

# Human-readable labels for the four frequencies, indexed by periods/year.
_PERIOD_LABELS: dict[int, str] = {
    52: "Weekly (52)",
    26: "Bi-weekly (26)",
    24: "Semi-monthly (24)",
    12: "Monthly (12)",
}
# Editor order (the frequency selector and the stack share it).
_PERIOD_ORDER: tuple[int, ...] = (52, 26, 24, 12)

# Rule-kind display labels.
_RULE_KIND_LABELS: dict[str, str] = {
    RULE_NTH_WEEKDAY: "Nth weekday of the month",
    RULE_DAY_OF_MONTH: "Day of the month",
    RULE_TWO_DAYS: "Two days each month",
    RULE_ANCHOR_CYCLE: "Every 14 days from an anchor date",
    RULE_WEEKDAY_ANCHOR: "Weekly on a weekday",
}

# Period-derivation display labels.
_PERIOD_RULE_LABELS: dict[str, str] = {
    PERIOD_PRIOR: "Prior completed period (arrears)",
    PERIOD_ENDS_ON_PAY_DATE: "Period ends on the pay date",
    PERIOD_CALENDAR_MONTH: "Calendar month",
}

# Ordinal choices for an nth-weekday rule (label, encoded value).
_ORDINAL_CHOICES: tuple[tuple[str, int], ...] = (
    ("1st", 1),
    ("2nd", 2),
    ("3rd", 3),
    ("4th", 4),
    ("Last", ORDINAL_LAST),
)


def _day_choices() -> tuple[tuple[str, int], ...]:
    """Return the day-of-month combo choices (1-31 plus the two *last* sentinels)."""
    days: list[tuple[str, int]] = [(str(day), day) for day in range(1, 32)]
    days.append(("Last day", DOM_LAST_DAY))
    days.append(("Last business day", DOM_LAST_BUSINESS_DAY))
    return tuple(days)


class FrequencyScheduleEditor(QWidget):
    """The rule editor for one pay frequency.

    Shows an enable checkbox, a rule-kind selector (with the kinds valid for the
    frequency), the anchor fields that kind needs, and the period-derivation
    selector. Anchor fields not relevant to the current rule kind are hidden.
    """

    def __init__(self, pay_period: int, parent: QWidget | None = None) -> None:
        """Build the editor for ``pay_period`` (52/26/24/12)."""
        super().__init__(parent)
        self.pay_period = pay_period

        self.enabled_check = QCheckBox("Use a pay-schedule rule for this frequency")
        self.enabled_check.setToolTip(help_text.SCHEDULE["enabled"])
        self.enabled_check.toggled.connect(self._on_enabled_toggled)

        self.rule_kind_combo = QComboBox()
        for kind in RULE_KINDS_BY_PERIOD[pay_period]:
            self.rule_kind_combo.addItem(_RULE_KIND_LABELS[kind], kind)
        self.rule_kind_combo.setToolTip(help_text.SCHEDULE["rule_kind"])
        self.rule_kind_combo.currentIndexChanged.connect(lambda _i: self._update_visibility())

        self.weekday_combo = QComboBox()
        for index, name in enumerate(WEEKDAY_NAMES):
            self.weekday_combo.addItem(name, index)
        self.weekday_combo.setToolTip(help_text.SCHEDULE["weekday"])

        self.ordinal_combo = QComboBox()
        for label, value in _ORDINAL_CHOICES:
            self.ordinal_combo.addItem(label, value)
        self.ordinal_combo.setToolTip(help_text.SCHEDULE["ordinal"])

        self.day1_combo = self._make_day_combo()
        self.day2_combo = self._make_day_combo()

        self.anchor_date_edit = QDateEdit()
        self.anchor_date_edit.setCalendarPopup(True)
        self.anchor_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.anchor_date_edit.setDate(QDate.currentDate())
        self.anchor_date_edit.setToolTip(help_text.SCHEDULE["anchor_date"])

        self.period_rule_combo = QComboBox()
        for period_rule in self._period_rules_for_period():
            self.period_rule_combo.addItem(_PERIOD_RULE_LABELS[period_rule], period_rule)
        self.period_rule_combo.setToolTip(help_text.SCHEDULE["period_rule"])

        self._form = QFormLayout()
        self._form.addRow("", self.enabled_check)
        self._form.addRow("Rule", self.rule_kind_combo)
        self._weekday_row = self._add_row("Weekday", self.weekday_combo)
        self._ordinal_row = self._add_row("Which", self.ordinal_combo)
        self._day1_row = self._add_row("Day", self.day1_combo)
        self._day2_row = self._add_row("Second day", self.day2_combo)
        self._anchor_row = self._add_row("Anchor pay date", self.anchor_date_edit)
        self._form.addRow("Pay period covers", self.period_rule_combo)

        note = QLabel(
            "The suggested pay date rolls forward off weekends and statutory holidays "
            "to the next business day; the pay period stays anchored to the scheduled "
            "date. Every field is editable in the New Pay Run dialog."
        )
        note.setWordWrap(True)
        mark_hint_label(note)

        layout = QVBoxLayout(self)
        layout.addLayout(self._form)
        layout.addWidget(note)
        layout.addStretch(1)

        self._on_enabled_toggled(self.enabled_check.isChecked())
        self._update_visibility()

    # --- construction helpers --------------------------------------------- #
    @staticmethod
    def _make_day_combo() -> QComboBox:
        combo = QComboBox()
        for label, value in _day_choices():
            combo.addItem(label, value)
        return combo

    def _add_row(self, label: str, field: QWidget) -> QLabel:
        """Add a form row and return its label widget (so the row can be hidden)."""
        label_widget = QLabel(label)
        self._form.addRow(label_widget, field)
        return label_widget

    def _period_rules_for_period(self) -> tuple[str, ...]:
        """Return the period-derivation rules valid for this frequency."""
        if self.pay_period == 12:
            return (PERIOD_PRIOR, PERIOD_ENDS_ON_PAY_DATE, PERIOD_CALENDAR_MONTH)
        return (PERIOD_PRIOR, PERIOD_ENDS_ON_PAY_DATE)

    # --- dynamic behaviour ------------------------------------------------ #
    def _current_rule_kind(self) -> str:
        return str(self.rule_kind_combo.currentData())

    def _on_enabled_toggled(self, enabled: bool) -> None:
        """Enable/disable the rule controls with the checkbox."""
        for widget in (
            self.rule_kind_combo,
            self.weekday_combo,
            self.ordinal_combo,
            self.day1_combo,
            self.day2_combo,
            self.anchor_date_edit,
            self.period_rule_combo,
        ):
            widget.setEnabled(enabled)

    def _set_row_visible(self, label: QLabel, field: QWidget, visible: bool) -> None:
        label.setVisible(visible)
        field.setVisible(visible)

    def _update_visibility(self) -> None:
        """Show only the anchor fields the current rule kind needs."""
        kind = self._current_rule_kind()
        self._set_row_visible(
            self._weekday_row, self.weekday_combo, kind in (RULE_NTH_WEEKDAY, RULE_WEEKDAY_ANCHOR)
        )
        self._set_row_visible(self._ordinal_row, self.ordinal_combo, kind == RULE_NTH_WEEKDAY)
        self._set_row_visible(
            self._day1_row, self.day1_combo, kind in (RULE_DAY_OF_MONTH, RULE_TWO_DAYS)
        )
        self._set_row_visible(self._day2_row, self.day2_combo, kind == RULE_TWO_DAYS)
        self._set_row_visible(self._anchor_row, self.anchor_date_edit, kind == RULE_ANCHOR_CYCLE)

    # --- load / read ------------------------------------------------------ #
    def load(self, schedule: PaySchedule | None) -> None:
        """Populate the editor from ``schedule`` (or reset when ``None``)."""
        if schedule is None:
            self.enabled_check.setChecked(False)
            self._on_enabled_toggled(False)
            return
        self.enabled_check.setChecked(schedule.active)
        self._select_data(self.rule_kind_combo, schedule.rule_kind)
        if schedule.weekday is not None:
            self._select_data(self.weekday_combo, schedule.weekday)
        if schedule.ordinal is not None:
            self._select_data(self.ordinal_combo, schedule.ordinal)
        if schedule.day_of_month is not None:
            self._select_data(self.day1_combo, schedule.day_of_month)
        if schedule.second_day_of_month is not None:
            self._select_data(self.day2_combo, schedule.second_day_of_month)
        if schedule.anchor_date is not None:
            self.anchor_date_edit.setDate(
                QDate(
                    schedule.anchor_date.year, schedule.anchor_date.month, schedule.anchor_date.day
                )
            )
        self._select_data(self.period_rule_combo, schedule.period_rule)
        self._on_enabled_toggled(schedule.active)
        self._update_visibility()

    def schedule(self) -> PaySchedule | None:
        """Return the rule for this frequency, or ``None`` when disabled.

        Raises:
            ValueError: If the enabled rule fails model validation.
        """
        if not self.enabled_check.isChecked():
            return None
        kind = self._current_rule_kind()
        return PaySchedule(
            pay_period=self.pay_period,
            rule_kind=kind,
            weekday=(
                int(self.weekday_combo.currentData())
                if kind in (RULE_NTH_WEEKDAY, RULE_WEEKDAY_ANCHOR)
                else None
            ),
            ordinal=int(self.ordinal_combo.currentData()) if kind == RULE_NTH_WEEKDAY else None,
            day_of_month=(
                int(self.day1_combo.currentData())
                if kind in (RULE_DAY_OF_MONTH, RULE_TWO_DAYS)
                else None
            ),
            second_day_of_month=(
                int(self.day2_combo.currentData()) if kind == RULE_TWO_DAYS else None
            ),
            anchor_date=self._anchor_date() if kind == RULE_ANCHOR_CYCLE else None,
            period_rule=str(self.period_rule_combo.currentData()),
        )

    def _anchor_date(self) -> date:
        qdate = self.anchor_date_edit.date()
        return date(qdate.year(), qdate.month(), qdate.day())

    @staticmethod
    def _select_data(combo: QComboBox, value: object) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)


class PayScheduleTab(QWidget):
    """The Settings *Pay Schedule* tab: a frequency selector over four editors."""

    def __init__(self, parent: QWidget | None = None, *, db_path: Path | str | None = None) -> None:
        """Build the tab and load the current rules for every frequency."""
        super().__init__(parent)
        self._db_path = db_path

        self.frequency_combo = QComboBox()
        self.frequency_combo.setToolTip(help_text.SCHEDULE["frequency"])
        self.stack = QStackedWidget()
        self._editors: dict[int, FrequencyScheduleEditor] = {}
        for pay_period in _PERIOD_ORDER:
            self.frequency_combo.addItem(_PERIOD_LABELS[pay_period], pay_period)
            editor = FrequencyScheduleEditor(pay_period)
            self._editors[pay_period] = editor
            self.stack.addWidget(editor)
        self.frequency_combo.currentIndexChanged.connect(self.stack.setCurrentIndex)

        intro = QLabel(
            "Set a rule per pay frequency so the New Pay Run dialog pre-fills the "
            "next pay date and period. Every field stays editable on the run itself."
        )
        intro.setWordWrap(True)

        selector = QFormLayout()
        selector.addRow("Frequency", self.frequency_combo)

        layout = QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addLayout(selector)
        layout.addWidget(self.stack)

        self.load()

    def editor(self, pay_period: int) -> FrequencyScheduleEditor:
        """Return the editor for ``pay_period`` (used by tests and Save)."""
        return self._editors[pay_period]

    def load(self) -> None:
        """Populate every editor from the persisted rules."""
        by_period = {rule.pay_period: rule for rule in list_schedules(db_path=self._db_path)}
        for pay_period, editor in self._editors.items():
            editor.load(by_period.get(pay_period))

    def save(self) -> None:
        """Persist every editor: upsert an enabled rule, delete a disabled one.

        Raises:
            ValueError: If an enabled editor holds an invalid rule (the frequency
                is named so the caller can report which one).
        """
        for pay_period, editor in self._editors.items():
            try:
                rule = editor.schedule()
            except ValueError as exc:
                raise ValueError(f"{_PERIOD_LABELS[pay_period]}: {exc}") from exc
            if rule is None:
                delete_schedule(pay_period, db_path=self._db_path)
            else:
                save_schedule(rule, db_path=self._db_path)
