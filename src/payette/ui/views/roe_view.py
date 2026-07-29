# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The Record of Employment (ROE) issuing view.

A modeless workspace panel that issues a Service Canada ROE for an employee. Choosing an
employee computes the ROE core fields from finalized pay-run history (blocks
10/11/12, 15A/15B/15C, pay-period type) and prefills the editable form; the
operator supplies the block-16 reason and may adjust the dates, override the
block-15A insurable hours (needed when history has salaried/unrecorded hours),
and add separation payments (block 17) and a comment (block 18). The two generate
actions write the **ROE data-entry sheet** (PDF) and the **ROE Web bulk
payroll-extract XML**; each runs on a :class:`~payette.ui.workers.Worker` so the
window stays responsive. The operator uploads/keys the ROE into ROE Web
themselves — Payette never submits.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError
from PySide6.QtCore import QDate, QThreadPool, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.roe import ROE_LANGUAGES, ROE_REASON_CODES, RoeData
from payette.models.validators import parse_money
from payette.services import (
    RoeServiceError,
    assemble_roe,
    compute_roe_history,
    generate_roe_sheet,
    generate_roe_xml,
    list_employees,
)
from payette.services.roe import RoeComputation
from payette.ui import help_text
from payette.ui.dialogs._form_helpers import format_validation_error, text_or_none
from payette.ui.panels.base import WorkspacePanel
from payette.ui.workers import Worker, cancel_workers

_logger = get_logger("payette.ui.roe_view")


def _to_qdate(value: date) -> QDate:
    """Convert a Python date to a Qt ``QDate``."""
    return QDate(value.year, value.month, value.day)


def _from_qdate(value: QDate) -> date:
    """Convert a Qt ``QDate`` to a Python date."""
    return date(value.year(), value.month(), value.day())


class RoeView(WorkspacePanel):
    """Modeless workspace panel to compute and issue a Record of Employment."""

    PANEL_ID = "roe"
    PANEL_TITLE = "Record of Employment"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the employee selector, editable ROE form, and generate actions.

        Args:
            parent: Optional parent widget.
            db_path: Optional database target. Defaults to the configured database.
        """
        super().__init__(parent, db_path=db_path)
        self._active_workers: list[Worker] = []
        self._computation: RoeComputation | None = None
        self.resize(560, 640)

        self.employee_combo = QComboBox()
        self.employee_combo.currentIndexChanged.connect(lambda _i: self._on_employee_changed())

        self.reason_combo = QComboBox()
        for letter, description in ROE_REASON_CODES.items():
            self.reason_combo.addItem(f"{letter} — {description}", letter)

        self.first_day = QDateEdit()
        self.last_day = QDateEdit()
        self.final_pe = QDateEdit()
        for edit in (self.first_day, self.last_day, self.final_pe):
            edit.setCalendarPopup(True)
            edit.setDisplayFormat("yyyy-MM-dd")

        self.occupation_edit = QLineEdit()

        self.recall_check = QCheckBox("Expected date of recall")
        self.recall_date = QDateEdit()
        self.recall_date.setCalendarPopup(True)
        self.recall_date.setDisplayFormat("yyyy-MM-dd")
        self.recall_date.setEnabled(False)
        self.recall_check.toggled.connect(self.recall_date.setEnabled)

        self.hours_edit = QLineEdit()
        self.hours_note = QLabel("")
        self.hours_note.setWordWrap(True)

        self.earnings_label = QLabel("—")
        self.period_label = QLabel("—")

        self.vacation_edit = QLineEdit()
        self.stat_edit = QLineEdit()
        self.other_edit = QLineEdit()
        self.comment_edit = QLineEdit()
        self.serial_edit = QLineEdit()

        self.language_combo = QComboBox()
        for code in ROE_LANGUAGES:
            self.language_combo.addItem(code, code)

        self.employee_combo.setToolTip(help_text.ROE["employee"])
        self.reason_combo.setToolTip(help_text.ROE["reason"])
        self.first_day.setToolTip(help_text.ROE["first_day"])
        self.last_day.setToolTip(help_text.ROE["last_day"])
        self.final_pe.setToolTip(help_text.ROE["final_pe"])
        self.occupation_edit.setToolTip(help_text.ROE["occupation"])
        self.recall_check.setToolTip(help_text.ROE["recall"])
        self.recall_date.setToolTip(help_text.ROE["recall_date"])
        self.hours_edit.setToolTip(help_text.ROE["hours"])
        self.vacation_edit.setToolTip(help_text.ROE["vacation"])
        self.stat_edit.setToolTip(help_text.ROE["stat"])
        self.other_edit.setToolTip(help_text.ROE["other"])
        self.comment_edit.setToolTip(help_text.ROE["comment"])
        self.serial_edit.setToolTip(help_text.ROE["serial"])
        self.language_combo.setToolTip(help_text.ROE["language"])

        form = QFormLayout()
        form.addRow("Employee:", self.employee_combo)
        form.addRow("Block 6 — Pay period type:", self.period_label)
        form.addRow("Block 16 — Reason for issuing:", self.reason_combo)
        form.addRow("Block 10 — First day worked:", self.first_day)
        form.addRow("Block 11 — Last day for which paid:", self.last_day)
        form.addRow("Block 12 — Final pay period ending:", self.final_pe)
        form.addRow("Block 13 — Occupation:", self.occupation_edit)
        form.addRow(self.recall_check, self.recall_date)
        form.addRow("Block 15A — Total insurable hours:", self.hours_edit)
        form.addRow("", self.hours_note)
        form.addRow("Block 15B — Total insurable earnings:", self.earnings_label)
        form.addRow("Block 17A — Vacation pay:", self.vacation_edit)
        form.addRow("Block 17B — Statutory holiday pay:", self.stat_edit)
        form.addRow("Block 17C — Other monies:", self.other_edit)
        form.addRow("Block 18 — Comment:", self.comment_edit)
        form.addRow("Block 20 — Communication preference:", self.language_combo)
        form.addRow("Block 1 — Serial number:", self.serial_edit)

        self.sheet_button = QPushButton("ROE Sheet PDF…")
        self.xml_button = QPushButton("ROE Bulk XML…")
        self.sheet_button.clicked.connect(self._on_generate_sheet)
        self.xml_button.clicked.connect(self._on_generate_xml)
        actions = QHBoxLayout()
        actions.addWidget(self.sheet_button)
        actions.addWidget(self.xml_button)
        actions.addStretch(1)

        self._note = QLabel(
            "Figures are computed from finalized pay-run history. Block 16 (Other/K) "
            "requires a Block 18 comment. Upload the XML or key the sheet into ROE Web "
            "yourself — Payette never submits."
        )
        self._note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(actions)
        layout.addWidget(self._note)

        self._load_employees()

    def refresh(self) -> None:
        """Reload the employee list and recompute the current ROE."""
        self._load_employees()

    def teardown(self) -> None:
        """Cancel and detach in-flight ROE generation workers before close."""
        cancel_workers(self._active_workers)
        self._active_workers.clear()

    def _load_employees(self) -> None:
        """Populate the employee combo, terminated employees first."""
        employees = list_employees(db_path=self._db_path)
        employees.sort(
            key=lambda e: (e.status != "terminated", e.last_name.lower(), e.first_name.lower())
        )
        self.employee_combo.blockSignals(True)
        self.employee_combo.clear()
        for employee in employees:
            flag = "" if employee.status == "terminated" else " [active]"
            name = f"{employee.last_name}, {employee.first_name}"
            label = f"{name} ({employee.employee_number}){flag}"
            self.employee_combo.addItem(label, employee.id)
        self.employee_combo.blockSignals(False)
        if self.employee_combo.count() == 0:
            self._set_actions_enabled(False)
            self._note.setText("No employees exist yet. Add an employee before issuing a ROE.")
            return
        self._on_employee_changed()

    @property
    def employee_id(self) -> int | None:
        """The currently selected employee id, or ``None`` if the combo is empty."""
        data = self.employee_combo.currentData()
        return int(data) if data is not None else None

    def _set_actions_enabled(self, enabled: bool) -> None:
        """Enable or disable the generate actions."""
        self.sheet_button.setEnabled(enabled)
        self.xml_button.setEnabled(enabled)

    def _on_employee_changed(self) -> None:
        """Compute the ROE history for the selected employee and prefill the form."""
        employee_id = self.employee_id
        if employee_id is None:
            return
        try:
            computation = compute_roe_history(employee_id, db_path=self._db_path)
        except RoeServiceError as exc:
            self._computation = None
            self._set_actions_enabled(False)
            self.earnings_label.setText("—")
            self.period_label.setText("—")
            self.hours_note.setText(str(exc))
            return

        self._computation = computation
        self._set_actions_enabled(True)
        self.period_label.setText(computation.pay_period_type)
        self.first_day.setDate(_to_qdate(computation.first_day_worked))
        self.last_day.setDate(_to_qdate(computation.last_day_paid))
        self.final_pe.setDate(_to_qdate(computation.final_pay_period_end))
        self.hours_edit.setText(f"{computation.total_insurable_hours:.2f}")
        self.earnings_label.setText(
            f"{computation.total_insurable_earnings:,.2f} "
            f"({len(computation.pay_periods)} pay period(s))"
        )
        if computation.hours_complete:
            self.hours_note.setText("")
        else:
            self.hours_note.setText(
                "Some pay periods have no recorded hours (e.g. salaried); the computed "
                "total is incomplete — enter the correct total insurable hours before filing."
            )

    def _build_roe(self) -> RoeData | None:
        """Assemble a :class:`~payette.models.roe.RoeData` from the current form.

        Returns the assembled ROE, or ``None`` after showing an error message.
        """
        employee_id = self.employee_id
        if employee_id is None:
            return None
        try:
            hours_text = self.hours_edit.text().strip()
            total_hours = parse_money(hours_text) if hours_text else None
            vacation = self._optional_money(self.vacation_edit, "Block 17A vacation pay")
            stat = self._optional_money(self.stat_edit, "Block 17B statutory holiday pay")
            other = self._optional_money(self.other_edit, "Block 17C other monies")
        except ValueError as exc:
            QMessageBox.warning(self, "Record of Employment", str(exc))
            return None

        recall = _from_qdate(self.recall_date.date()) if self.recall_check.isChecked() else None
        try:
            return assemble_roe(
                employee_id,
                reason_code=self.reason_combo.currentData(),
                first_day_worked=_from_qdate(self.first_day.date()),
                last_day_paid=_from_qdate(self.last_day.date()),
                final_pay_period_end=_from_qdate(self.final_pe.date()),
                occupation=text_or_none(self.occupation_edit),
                expected_recall_date=recall,
                total_insurable_hours=total_hours,
                vacation_pay=vacation,
                stat_holiday_pay=stat,
                other_monies=other,
                comment=text_or_none(self.comment_edit),
                serial_number=text_or_none(self.serial_edit),
                language=self.language_combo.currentData(),
                db_path=self._db_path,
            )
        except ValidationError as exc:
            QMessageBox.warning(
                self,
                "Record of Employment",
                f"The ROE is not valid:\n{format_validation_error(exc)}",
            )
            return None
        except RoeServiceError as exc:
            QMessageBox.warning(self, "Record of Employment", str(exc))
            return None

    def _optional_money(self, edit: QLineEdit, label: str) -> Decimal | None:
        """Parse an optional money field, raising ``ValueError`` with a field label."""
        text = edit.text().strip()
        if not text:
            return None
        try:
            return parse_money(text)
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc

    def _on_generate_sheet(self) -> None:
        """Assemble the ROE and render the data-entry sheet PDF on a worker."""
        roe = self._build_roe()
        if roe is None:
            return
        path = self._ask_save_path("Save ROE data-entry sheet", self._default_name(roe, "pdf"))
        if path is None:
            return
        self._start_output_worker(
            lambda: generate_roe_sheet(roe, path), artifact="ROE sheet", open_path=path
        )

    def _on_generate_xml(self) -> None:
        """Assemble the ROE and render the ROE Web bulk XML on a worker."""
        roe = self._build_roe()
        if roe is None:
            return
        path = self._ask_save_path(
            "Save ROE bulk XML",
            self._default_name(roe, "xml"),
            file_filter="XML files (*.xml);;All files (*)",
        )
        if path is None:
            return
        self._start_output_worker(
            lambda: generate_roe_xml(roe, path), artifact="ROE bulk XML", open_path=path
        )

    def _default_name(self, roe: RoeData, extension: str) -> str:
        """Build a default filename for a ROE artifact.

        The employee name is operator-entered free text, so the stem is
        sanitized to a filename-safe character set (letters, digits, ``_``,
        ``-``) before use — path separators, ``..``, and drive/colon characters
        cannot leak into the pre-filled save-dialog name.
        """
        stem = f"roe_{roe.employee_last_name}_{roe.employee_first_name}"
        stem = stem.replace(" ", "_").lower()
        stem = re.sub(r"[^a-z0-9_-]", "", stem).strip("_") or "roe"
        return f"{stem}.{extension}"

    # ── Worker plumbing (mirrors the year-end view) ──────────────────────────

    def _ask_save_path(
        self, caption: str, default_name: str, *, file_filter: str = "PDF files (*.pdf)"
    ) -> str | None:
        """Show a save dialog and return the chosen path, or ``None`` if cancelled."""
        path, _ = QFileDialog.getSaveFileName(self, caption, default_name, file_filter)
        return path or None

    def _start_output_worker(self, fn: object, *, artifact: str, open_path: str) -> None:
        """Run an output generator on a worker, offering to open the file on success."""
        self.statusMessage(f"Generating {artifact.lower()}…")
        worker = Worker(fn)  # type: ignore[arg-type]
        worker.signals.finished.connect(
            lambda _result, w=worker: self._on_worker_finished(w, artifact, open_path)
        )
        worker.signals.error.connect(
            lambda message, w=worker: self._on_worker_error(w, artifact, message)
        )
        self._active_workers.append(worker)
        QThreadPool.globalInstance().start(worker)

    def _on_worker_finished(self, worker: Worker, artifact: str, open_path: str) -> None:
        """Drop the finished worker and offer to open the generated file."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self._offer_open(artifact, open_path)

    def _on_worker_error(self, worker: Worker, artifact: str, message: str) -> None:
        """Report a failed worker task to the operator."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self.statusMessage(f"{artifact} failed.")
        QMessageBox.warning(self, artifact, f"Could not generate {artifact.lower()}:\n{message}")

    def _offer_open(self, artifact: str, open_path: str) -> None:
        """Report a completed generation and offer to open the file."""
        self.statusMessage(f"{artifact} generated.")
        answer = QMessageBox.question(
            self,
            artifact,
            f"{artifact} saved to:\n{open_path}\n\nOpen it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(open_path))

    def statusMessage(self, message: str) -> None:  # noqa: N802 - Qt-style helper name
        """Show a transient message on the top-level window's status bar, if any.

        As a modeless panel the immediate parent is the ``QMdiSubWindow``, so this
        resolves the top-level window (the main window) to reach its status bar.
        """
        window = self.window()
        status = getattr(window, "statusBar", None)
        if callable(status):
            status().showMessage(message, 5000)
