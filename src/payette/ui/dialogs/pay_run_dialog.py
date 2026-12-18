# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The native pay-run dialog.

A basic modal review/finalize surface for a native payroll run: the operator
picks the pay date, period, and frequency; the table lists the active employees on
that frequency with editable *Hours* (hourly employees) and *Bonus* cells;
*Compute Draft* runs the calculation for every line and fills the read-only
deduction/net columns; *Finalize* locks the reviewed draft. The richer payment
output (paystubs, cheque, EFT) is handled separately.

The dialog is thin: it collects inputs, calls :mod:`payette.services.payruns`,
and renders the results. All calculation, YTD, and storage logic lives in the
service. The run computes inline — payroll math is fast and synchronous; no
worker thread is needed here.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QDate, Qt, QThreadPool, QUrl
from PySide6.QtGui import QDesktopServices, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.engine.editions import NoEditionError, resolve
from payette.logging import get_logger
from payette.models.benefit import BenefitInput
from payette.models.employee import Employee
from payette.models.payrun import LineInput, PayLine
from payette.models.validators import parse_money
from payette.services import (
    PayRunServiceError,
    RunTotals,
    create_native_draft,
    finalize_run,
    generate_cheque_register,
    generate_eft,
    generate_paystubs,
    get_benefit_inputs,
    get_lines,
    get_run,
    list_employees,
    load_app_settings,
    run_totals,
    suggest_for_run,
)
from payette.ui import help_text
from payette.ui.dialogs.benefit_entry_dialog import BenefitEntryDialog
from payette.ui.dialogs.payment_prompt_dialog import PaymentPromptDialog, PaymentSelection
from payette.ui.table_utils import configure_table, fit_table_columns
from payette.ui.theme import mark_error_label, mark_hint_label
from payette.ui.workers import Worker

_logger = get_logger("payette.ui.pay_run_dialog")

# Table columns. The first five (through Bonus) are inputs; the rest are filled
# read-only after a draft is computed.
_COL_NUMBER = 0
_COL_NAME = 1
_COL_TYPE = 2
_COL_HOURS = 3
_COL_BONUS = 4
_COL_GROSS = 5
_COL_FED = 6
_COL_PROV = 7
_COL_CPP = 8
_COL_CPP2 = 9
_COL_EI = 10
_COL_RPP = 11
_COL_UNION = 12
_COL_NET = 13
# Input-side column (read-only summary cell; edited via the "Benefits…" button).
_COL_BENEFITS = 14

_HEADERS: tuple[str, ...] = (
    "Employee #",
    "Name",
    "Type",
    "Hours",
    "Bonus",
    "Gross",
    "Federal tax",
    "Provincial tax",
    "CPP",
    "CPP2",
    "EI",
    "RPP",
    "Union dues",
    "Net",
    "Benefits",
)

# The output columns filled after Compute Draft (all read-only).
_OUTPUT_COLUMNS: tuple[int, ...] = (
    _COL_GROSS,
    _COL_FED,
    _COL_PROV,
    _COL_CPP,
    _COL_CPP2,
    _COL_EI,
    _COL_RPP,
    _COL_UNION,
    _COL_NET,
)

# Qt.ItemDataRole under which each row stores its employee id (on column 0).
_ID_ROLE = int(Qt.ItemDataRole.UserRole)

# The four standard pay-period frequencies (periods/year) and their labels.
_PAY_PERIOD_CHOICES: tuple[tuple[int, str], ...] = (
    (52, "Weekly (52)"),
    (26, "Bi-weekly (26)"),
    (24, "Semi-monthly (24)"),
    (12, "Monthly (12)"),
)


class PayRunDialog(QDialog):
    """Modal dialog to compute, review, and finalize a native pay run."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
        pay_run_id: int | None = None,
    ) -> None:
        """Build the run form and employee table and load the initial roster.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target for the service calls. Defaults to
                the configured database.
            pay_run_id: Optional existing **draft** run to reopen. When given, the
                form is seeded from that run — its dates/frequency, the operator's
                per-employee hours/bonus/benefits, and the stored results — with
                Finalize enabled, so the draft can be reviewed, edited, or finalized
                (the standard path a reopened finalized run lands on). ``None`` opens
                a fresh run.
        """
        super().__init__(parent)
        self._db_path = db_path
        self._draft_run_id: int | None = None
        self._finalized_run_id: int | None = None
        # An existing draft to reopen (resolved up front so the form can be seeded);
        # None for a fresh run.
        self._reopen_run = get_run(pay_run_id, db_path=db_path) if pay_run_id is not None else None
        # Taxable benefits entered per employee, keyed by employee id; folded into
        # that employee's LineInput on the next Compute Draft.
        self._benefits: dict[int, list[BenefitInput]] = {}
        # Hold in-flight output-generation workers so their WorkerSignals QObject
        # is not garbage-collected before the queued finished/error signal is
        # delivered on the GUI thread (see MainWindow._active_download_worker).
        self._active_workers: list[Worker] = []
        self.setWindowTitle("New Pay Run")
        self.setModal(True)
        self.resize(940, 520)

        self.pay_date_edit = self._make_date_edit()
        self.pay_date_edit.setToolTip(help_text.PAY_RUN["pay_date"])
        self.period_start_edit = self._make_date_edit()
        self.period_start_edit.setToolTip(help_text.PAY_RUN["period_start"])
        self.period_end_edit = self._make_date_edit()
        self.period_end_edit.setToolTip(help_text.PAY_RUN["period_end"])

        self.pay_period_combo = QComboBox()
        for value, label in _PAY_PERIOD_CHOICES:
            self.pay_period_combo.addItem(label, value)
        # Set before the signal is connected below so this seeding fires no reload.
        self.pay_period_combo.setCurrentIndex(self._initial_period_index())
        self.pay_period_combo.setToolTip(help_text.PAY_RUN["pay_period"])
        self.pay_period_combo.currentIndexChanged.connect(lambda _i: self._on_frequency_changed())

        form = QFormLayout()
        form.addRow("Pay date", self.pay_date_edit)
        form.addRow("Period start", self.period_start_edit)
        form.addRow("Period end", self.period_end_edit)
        form.addRow("Pay frequency", self.pay_period_combo)

        # Pre-fill hint for the schedule-suggested dates. Filled by
        # _apply_schedule_suggestion; stays a subtle, editable-values reminder.
        self.schedule_hint = QLabel("")
        self.schedule_hint.setWordWrap(True)
        mark_hint_label(self.schedule_hint)

        self.edition_warning = QLabel("")
        self.edition_warning.setWordWrap(True)
        self.edition_warning.setVisible(False)
        mark_error_label(self.edition_warning)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        for _col, _label in enumerate(_HEADERS):
            _item = self._model.horizontalHeaderItem(_col)
            if _item is not None:
                _item.setToolTip(help_text.TABLE_COLUMNS.get(_label, ""))

        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        # Resizable, content-sized columns, re-fitted when a draft fills the output
        # cells (values grow from "0.00") — all tables resize.
        configure_table(self.table)

        # Employer-side summary panel: employer CPP/CPP2/EI and the employee
        # remittance totals, filled after a draft is computed. Feeds remittances.
        self.summary_group = QGroupBox("Run totals")
        self.summary_label = QLabel("Compute a draft to see employer-side figures.")
        self.summary_label.setTextFormat(Qt.TextFormat.RichText)
        summary_layout = QVBoxLayout(self.summary_group)
        summary_layout.addWidget(self.summary_label)

        self.benefits_button = QPushButton("Benefits…")
        self.benefits_button.setToolTip(
            "Enter taxable benefits (automobile, housing/board & lodging) for the "
            "selected employee. They raise the tax/CPP/EI withheld and appear on the "
            "T4 (box 14 plus an Other Information code)."
        )
        self.compute_button = QPushButton("Compute Draft")
        self.finalize_button = QPushButton("Finalize")
        self.close_button = QPushButton("Close")
        self.finalize_button.setEnabled(False)
        self.benefits_button.clicked.connect(self._on_edit_benefits)
        self.compute_button.clicked.connect(self._on_compute)
        self.finalize_button.clicked.connect(self._on_finalize)
        self.close_button.clicked.connect(self.reject)

        buttons = QHBoxLayout()
        buttons.addWidget(self.benefits_button)
        buttons.addWidget(self.compute_button)
        buttons.addWidget(self.finalize_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.schedule_hint)
        layout.addWidget(self.edition_warning)
        layout.addWidget(self.table)
        layout.addWidget(self.summary_group)
        layout.addLayout(buttons)

        self.pay_date_edit.dateChanged.connect(lambda _d: self._check_edition_coverage())

        self._reload_roster()
        if self._reopen_run is not None:
            self._load_existing_draft()
        else:
            self._apply_schedule_suggestion()
        self._check_edition_coverage()

    def _initial_period_index(self) -> int:
        """Return the pay-frequency combo index to pre-select on open.

        Reopening a draft matches that run's frequency. Otherwise, if exactly one
        pay frequency is in use across the active roster, default to it (a
        single-frequency shop never has to change the field); with a mix — or no
        employees — fall back to bi-weekly.
        """
        if self._reopen_run is not None:
            return self._period_index(self._reopen_run.pay_period)

        roster = list_employees(db_path=self._db_path)
        in_use = {e.pay_period for e in roster if e.status == "active"}
        if len(in_use) == 1:
            return self._period_index(next(iter(in_use)))
        return self._period_index(26)  # bi-weekly

    @staticmethod
    def _period_index(pay_period: int) -> int:
        """Return the combo index for a pay-period value (bi-weekly if unknown)."""
        for index, (value, _label) in enumerate(_PAY_PERIOD_CHOICES):
            if value == pay_period:
                return index
        return 1  # bi-weekly (26)

    def _load_existing_draft(self) -> None:
        """Seed the form from the reopened draft: dates, inputs, benefits, results.

        Runs after the roster is loaded. Restores the stored dates and the
        operator's per-employee hours/bonus/benefits so a recompute reproduces the
        draft, fills the read-only result columns from the stored lines, and enables
        Finalize. The frequency combo was already pre-set to the run's frequency.
        """
        run = self._reopen_run
        assert run is not None and run.id is not None
        self.setWindowTitle(f"Edit Pay Run — {run.pay_date.isoformat()}")
        self._set_date_edit(self.pay_date_edit, run.pay_date)
        self._set_date_edit(self.period_start_edit, run.period_start)
        self._set_date_edit(self.period_end_edit, run.period_end)
        self.schedule_hint.setText(
            "Reopened draft — review and Finalize to lock it, or edit an input and "
            "Compute Draft to recompute. Every field is editable."
        )

        lines = get_lines(run.id, db_path=self._db_path)
        # Restore the operator's inputs so a recompute reproduces the draft.
        self._benefits = get_benefit_inputs(run.id, db_path=self._db_path)
        by_employee = {line.employee_id: line for line in lines}
        for row in range(self._model.rowCount()):
            id_item = self._model.item(row, _COL_NUMBER)
            employee_id = id_item.data(_ID_ROLE)
            line = by_employee.get(int(employee_id)) if employee_id is not None else None
            if line is None:  # pragma: no cover - reopened roster and run are in sync
                continue
            is_hourly = self._model.item(row, _COL_TYPE).text() == "hourly"
            if is_hourly and line.insurable_hours is not None:
                self._model.item(row, _COL_HOURS).setText(f"{line.insurable_hours.normalize():f}")
            self._model.item(row, _COL_BONUS).setText(f"{line.bonus:.2f}")
            self._update_benefit_cell(row, int(employee_id))

        self._populate_results(lines)
        self._draft_run_id = run.id
        self._update_summary(run.id)
        self.finalize_button.setEnabled(True)

    @staticmethod
    def _make_date_edit() -> QDateEdit:
        """Return a calendar-popup date editor defaulting to today."""
        edit = QDateEdit()
        edit.setCalendarPopup(True)
        edit.setDisplayFormat("yyyy-MM-dd")
        edit.setDate(QDate.currentDate())
        return edit

    def _selected_pay_period(self) -> int:
        """Return the pay-period frequency currently chosen in the combo."""
        return int(self.pay_period_combo.currentData())

    def _on_frequency_changed(self) -> None:
        """Reload the roster and re-apply the schedule suggestion for the frequency."""
        self._reload_roster()
        self._apply_schedule_suggestion()

    def _apply_schedule_suggestion(self) -> None:
        """Pre-fill the date fields from the pay-schedule rule for this frequency.

        Looks up the schedule rule for the selected frequency and, if one is set,
        fills the pay date and period bounds (always editable). With no rule, the
        fields fall back to today and the hint says so. A schedule lookup must
        never block starting a run, so any error degrades to the no-rule path.
        """
        try:
            suggestion = suggest_for_run(self._selected_pay_period(), db_path=self._db_path)
        except Exception:  # a schedule issue must never block starting a run
            _logger.warning("pay_schedule_suggestion_failed", exc_info=True)
            suggestion = None

        if suggestion is None:
            today = QDate.currentDate()
            for edit in (self.pay_date_edit, self.period_start_edit, self.period_end_edit):
                edit.setDate(today)
            self.schedule_hint.setText(
                "No pay-schedule rule is set for this frequency — dates default to "
                "today. Set one in Settings ▸ Pay Schedule."
            )
            return

        self._set_date_edit(self.pay_date_edit, suggestion.pay_date)
        self._set_date_edit(self.period_start_edit, suggestion.period_start)
        self._set_date_edit(self.period_end_edit, suggestion.period_end)
        self.schedule_hint.setText(
            "Suggested from your pay schedule — every field is editable. The pay date "
            "rolls forward off weekends and statutory holidays to the next business "
            "day; the period stays anchored to the scheduled date."
        )

    @staticmethod
    def _set_date_edit(edit: QDateEdit, value: date) -> None:
        """Set a :class:`QDateEdit` from a :class:`datetime.date`."""
        edit.setDate(QDate(value.year, value.month, value.day))

    def _reload_roster(self) -> None:
        """Load active employees for the selected frequency into the table.

        Clears any previously computed draft (changing the roster invalidates it).
        """
        self._draft_run_id = None
        self.finalize_button.setEnabled(False)
        self.summary_label.setText("Compute a draft to see employer-side figures.")
        # The roster (and thus the eligible employees) changed; drop any benefits
        # entered for the previous roster so none leak onto a different employee set.
        self._benefits = {}
        pay_period = self._selected_pay_period()

        self._model.removeRows(0, self._model.rowCount())
        for employee in list_employees(db_path=self._db_path):
            if employee.status != "active" or employee.pay_period != pay_period:
                continue
            self._append_employee_row(employee)
        fit_table_columns(self.table)

    def _append_employee_row(self, employee: Employee) -> None:
        """Append one employee as an input row (hours editable only if hourly)."""
        number_item = QStandardItem(employee.employee_number)
        number_item.setData(employee.id, _ID_ROLE)
        number_item.setEditable(False)

        name_item = QStandardItem(employee.full_name)
        name_item.setEditable(False)
        type_item = QStandardItem(employee.pay_type)
        type_item.setEditable(False)

        hours_item = QStandardItem("")
        # Hours apply to hourly employees only; lock the cell for salaried.
        if employee.pay_type != "hourly":
            hours_item.setEditable(False)
            hours_item.setText("—")
        bonus_item = QStandardItem("0.00")

        row = [number_item, name_item, type_item, hours_item, bonus_item]
        # Output columns start blank and read-only.
        for _ in _OUTPUT_COLUMNS:
            output_item = QStandardItem("")
            output_item.setEditable(False)
            row.append(output_item)
        # Benefits summary cell (read-only; edited via the "Benefits…" button).
        benefits_item = QStandardItem("—")
        benefits_item.setEditable(False)
        row.append(benefits_item)
        self._model.appendRow(row)

    def _collect_line_inputs(self) -> dict[int, LineInput]:
        """Read hours/bonus from the table into per-employee :class:`LineInput`.

        Raises:
            ValueError: If a bonus or hourly-hours cell is not a valid amount.
        """
        inputs: dict[int, LineInput] = {}
        for row in range(self._model.rowCount()):
            id_item = self._model.item(row, _COL_NUMBER)
            employee_id = id_item.data(_ID_ROLE)
            if employee_id is None:  # pragma: no cover - every row is id-tagged
                continue
            is_hourly = self._model.item(row, _COL_TYPE).text() == "hourly"

            hours: Decimal | None = None
            if is_hourly:
                hours_text = self._model.item(row, _COL_HOURS).text().strip()
                if hours_text:
                    hours = parse_money(hours_text)

            bonus_text = self._model.item(row, _COL_BONUS).text().strip()
            bonus = parse_money(bonus_text) if bonus_text else Decimal("0")

            inputs[int(employee_id)] = LineInput(
                employee_id=int(employee_id),
                hours=hours,
                bonus=bonus,
                benefits=self._benefits.get(int(employee_id), []),
            )
        return inputs

    def _on_edit_benefits(self) -> None:
        """Open the benefit editor for the selected employee and store the result.

        Seeds the editor from the employee's current benefits; on accept it stores
        the edited list and updates the row's Benefits cell. If a draft has already
        been computed, it recomputes so the box amounts/net reflect the change.
        """
        row = self.table.currentIndex().row()
        if row < 0:
            QMessageBox.information(
                self, "Benefits", "Select an employee row first, then click Benefits…"
            )
            return
        id_item = self._model.item(row, _COL_NUMBER)
        employee_id = id_item.data(_ID_ROLE)
        if employee_id is None:  # pragma: no cover - every row is id-tagged
            return
        employee_id = int(employee_id)

        dialog = BenefitEntryDialog(self, benefits=self._benefits.get(employee_id, []))
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        benefits = dialog.benefits()
        if benefits:
            self._benefits[employee_id] = benefits
        else:
            self._benefits.pop(employee_id, None)
        self._update_benefit_cell(row, employee_id)
        # Reflect the change immediately when a draft already exists.
        if self._draft_run_id is not None:
            self._on_compute()

    def _update_benefit_cell(self, row: int, employee_id: int) -> None:
        """Render the Benefits summary cell for one row (count + total, or ``—``)."""
        benefits = self._benefits.get(employee_id, [])
        item = self._model.item(row, _COL_BENEFITS)
        if not benefits:
            item.setText("—")
            return
        total = sum((b.amount for b in benefits), Decimal("0"))
        item.setText(f"{len(benefits)} · {total:,.2f}")

    def _check_edition_coverage(self) -> None:
        """Warn and block Compute when no tax edition covers the chosen pay date."""
        if self._finalized_run_id is not None:
            return
        try:
            resolve(self._python_date(self.pay_date_edit), db_path=self._db_path)
        except NoEditionError as exc:
            self.edition_warning.setText(str(exc))
            self.edition_warning.setVisible(True)
            self.compute_button.setEnabled(False)
            return
        self.edition_warning.setVisible(False)
        self.compute_button.setEnabled(True)

    def _on_compute(self) -> None:
        """Compute the draft run and fill the read-only deduction columns."""
        try:
            inputs = self._collect_line_inputs()
        except ValueError as exc:
            QMessageBox.warning(self, "Compute draft", f"Invalid input: {exc}")
            return

        try:
            result = create_native_draft(
                pay_date=self._python_date(self.pay_date_edit),
                period_start=self._python_date(self.period_start_edit),
                period_end=self._python_date(self.period_end_edit),
                pay_period=self._selected_pay_period(),
                line_inputs=inputs,
                db_path=self._db_path,
            )
        except (NoEditionError, PayRunServiceError, ValueError) as exc:
            QMessageBox.warning(self, "Compute draft", str(exc))
            return

        run = result.run
        self._draft_run_id = run.id
        self._populate_results(get_lines(run.id, db_path=self._db_path) if run.id else [])
        if run.id is not None:
            self._update_summary(run.id)
        self.finalize_button.setEnabled(bool(self._draft_run_id))
        if result.excluded:
            skipped = "\n".join(
                f"• {e.employee_number} {e.name}: {e.reason}" for e in result.excluded
            )
            QMessageBox.information(
                self,
                "Compute draft",
                f"{len(result.excluded)} employee(s) were skipped and not included in "
                f"this run:\n\n{skipped}\n\nEnter their pay via an imported entry.",
            )
        self.statusMessage("Draft computed. Review, then Finalize to lock the run.")

    def _populate_results(self, lines: list[PayLine]) -> None:
        """Fill the output columns from the computed lines, matched by employee."""
        by_employee = {line.employee_id: line for line in lines}
        for row in range(self._model.rowCount()):
            employee_id = self._model.item(row, _COL_NUMBER).data(_ID_ROLE)
            line = by_employee.get(int(employee_id)) if employee_id is not None else None
            if line is None:  # pragma: no cover - roster and run are in sync
                continue
            self._set_cell(row, _COL_GROSS, line.gross)
            self._set_cell(row, _COL_FED, line.federal_tax)
            self._set_cell(row, _COL_PROV, line.provincial_tax)
            self._set_cell(row, _COL_CPP, line.cpp)
            self._set_cell(row, _COL_CPP2, line.cpp2)
            self._set_cell(row, _COL_EI, line.ei)
            self._set_cell(row, _COL_RPP, line.rpp)
            self._set_cell(row, _COL_UNION, line.union_dues)
            self._set_cell(row, _COL_NET, line.net)
        # Output cells just grew from blank/"0.00" to real figures — re-fit widths.
        fit_table_columns(self.table)

    def _set_cell(self, row: int, column: int, value: Decimal) -> None:
        """Write a formatted monetary value into a read-only output cell."""
        self._model.item(row, column).setText(f"{value:.2f}")

    def _update_summary(self, pay_run_id: int) -> None:
        """Fill the run-totals panel with employee- and employer-side figures.

        Surfaces the employer CPP/CPP2/EI that the remittance path owes alongside
        the employee remittance totals, so the operator sees the full cost of the
        run before finalizing.
        """
        totals = run_totals(pay_run_id, db_path=self._db_path)
        self.summary_label.setText(self._summary_html(totals))

    @staticmethod
    def _summary_html(totals: RunTotals) -> str:
        """Render the run totals as a compact two-column rich-text summary."""

        def money(value: Decimal) -> str:
            return f"{value:,.2f}"

        employee = (
            f"<b>Employee side</b><br/>"
            f"Gross + bonus: {money(totals.gross + totals.bonus)}<br/>"
            f"Income tax: {money(totals.income_tax)}<br/>"
            f"CPP: {money(totals.cpp)} &nbsp; CPP2: {money(totals.cpp2)}<br/>"
            f"EI: {money(totals.ei)}<br/>"
            f"Net pay: {money(totals.net)}"
        )
        employer = (
            f"<b>Employer side</b> (feeds remittances)<br/>"
            f"Employer CPP: {money(totals.employer_cpp)}<br/>"
            f"Employer CPP2: {money(totals.employer_cpp2)}<br/>"
            f"Employer EI: {money(totals.employer_ei)}"
        )
        return (
            "<table width='100%'><tr>"
            f"<td valign='top'>{employee}</td>"
            f"<td valign='top'>{employer}</td>"
            "</tr></table>"
        )

    def _on_finalize(self) -> None:
        """Finalize (lock) the computed draft run, then prompt for output."""
        if self._draft_run_id is None:  # pragma: no cover - button gated on a draft
            return
        try:
            finalize_run(self._draft_run_id, db_path=self._db_path)
        except PayRunServiceError as exc:
            QMessageBox.warning(self, "Finalize pay run", str(exc))
            return

        self._finalized_run_id = self._draft_run_id
        _logger.info("pay_run_finalized_via_ui", pay_run_id=self._finalized_run_id)
        # The run is locked: no further computing/finalizing on this dialog.
        self.compute_button.setEnabled(False)
        self.finalize_button.setEnabled(False)
        self.statusMessage("Pay run finalized. Choose payment output.")
        self._offer_payment_output(self._finalized_run_id)

    def _offer_payment_output(self, pay_run_id: int) -> None:
        """Prompt for and dispatch the finalize-time payment output.

        Opens the payment prompt (pre-filled from ``payment_default``); for each
        chosen artifact a Qt save dialog picks the location and generation runs on
        a worker thread. Declining the prompt leaves the run finalized with no
        output produced.
        """
        payment_default = load_app_settings(db_path=self._db_path).payment_default
        prompt = PaymentPromptDialog(payment_default, parent=self)
        if prompt.exec() != QDialog.DialogCode.Accepted:
            self.statusMessage("Pay run finalized. No payment output generated.")
            return

        selection = prompt.selection()
        if not selection.any_selected:
            self.statusMessage("Pay run finalized. No payment output selected.")
            return

        self._dispatch_selected_output(pay_run_id, selection)

    def _dispatch_selected_output(self, pay_run_id: int, selection: PaymentSelection) -> None:
        """Collect save paths and start a worker for each selected artifact."""
        pay_date = self._python_date(self.pay_date_edit).isoformat()

        if selection.paystubs:
            path = self._ask_save_path("Save paystubs", f"paystubs_{pay_date}.pdf")
            if path is not None:
                self._start_output_worker(
                    generate_paystubs,
                    (pay_run_id, path),
                    {"db_path": self._db_path},
                    artifact="Paystubs",
                    open_path=path,
                )

        if selection.cheque_register:
            register_path = self._ask_save_path(
                "Save cheque register", f"cheque_register_{pay_date}.pdf"
            )
            # Cancelling this save must not abandon a separately-selected EFT file:
            # skip only the cheque register, matching the paystub block above.
            if register_path is not None:
                cheques_path: str | None = None
                if selection.printable_cheques:
                    cheques_path = self._ask_save_path(
                        "Save printable cheques", f"cheques_{pay_date}.pdf"
                    )
                self._start_output_worker(
                    generate_cheque_register,
                    (pay_run_id, register_path),
                    {
                        "include_cheques": cheques_path is not None,
                        "cheques_path": cheques_path,
                        "db_path": self._db_path,
                    },
                    artifact="Cheque register",
                    open_path=register_path,
                )

        if selection.eft:
            eft_path = self._ask_save_path(
                "Save EFT file",
                f"eft_{pay_date}.txt",
                file_filter="EFT files (*.txt);;All files (*)",
            )
            if eft_path is not None:
                self._start_output_worker(
                    generate_eft,
                    (pay_run_id, eft_path),
                    {"db_path": self._db_path},
                    artifact="EFT file",
                    open_path=eft_path,
                )

    def _ask_save_path(
        self, caption: str, default_name: str, *, file_filter: str = "PDF files (*.pdf)"
    ) -> str | None:
        """Show a save dialog and return the chosen path, or ``None`` if cancelled."""
        path, _ = QFileDialog.getSaveFileName(self, caption, default_name, file_filter)
        return path or None

    def _start_output_worker(
        self,
        fn: object,
        args: tuple[object, ...],
        kwargs: dict[str, object],
        *,
        artifact: str,
        open_path: str,
    ) -> None:
        """Run an output generator on a worker thread, reporting via message boxes."""
        self.statusMessage(f"Generating {artifact.lower()}…")
        worker = Worker(fn, *args, **kwargs)  # type: ignore[arg-type]
        worker.signals.finished.connect(
            lambda _result, w=worker: self._on_output_finished(w, artifact, open_path)
        )
        worker.signals.error.connect(
            lambda message, w=worker: self._on_output_error(w, artifact, message)
        )
        self._active_workers.append(worker)
        QThreadPool.globalInstance().start(worker)

    def _on_output_finished(self, worker: Worker, artifact: str, open_path: str) -> None:
        """Report a completed generation and offer to open the file."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self.statusMessage(f"{artifact} generated.")
        answer = QMessageBox.question(
            self,
            artifact,
            f"{artifact} saved to:\n{open_path}\n\nOpen it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(open_path))

    def _on_output_error(self, worker: Worker, artifact: str, message: str) -> None:
        """Report a failed generation to the operator."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self.statusMessage(f"{artifact} generation failed.")
        QMessageBox.warning(self, artifact, f"Could not generate {artifact.lower()}:\n{message}")

    def statusMessage(self, message: str) -> None:  # noqa: N802 - Qt-style helper name
        """Show a transient message on the parent window's status bar, if any."""
        parent = self.parent()
        status = getattr(parent, "statusBar", None)
        if callable(status):
            status().showMessage(message, 5000)

    @staticmethod
    def _python_date(edit: QDateEdit) -> date:
        """Convert a :class:`QDateEdit` value to a :class:`datetime.date`."""
        qdate = edit.date()
        return date(qdate.year(), qdate.month(), qdate.day())
