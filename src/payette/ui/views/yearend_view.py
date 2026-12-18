# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The year-end T4 view.

A modeless workspace panel presenting a tax year's T4 slips — one row per employee, showing
the key boxes — and letting the operator (re)compute them and generate the three
year-end artifacts: the T4 slip PDFs, the T4 Summary PDF, and the **CRA filing
XML** (``Submission → T619 + T4 → T4Slip* + T4Summary``). Generation runs on a
:class:`~payette.ui.workers.Worker` thread so the window
stays responsive; the operator uploads the XML themselves — the app never submits.

The table loads the **stored** slips (:func:`payette.services.list_t4_slips`), so
opening the view needs no CRA data. *Recompute* and the generate actions resolve
the year's CPP/EI maximums from the CRA edition in effect (for the box 24/26
caps); if that edition is not downloaded they fail with a clear message rather
than a guessed cap.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import cast

from PySide6.QtCore import Qt, QThreadPool, QUrl
from PySide6.QtGui import QDesktopServices, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.t4 import T4Slip
from payette.models.validators import parse_money
from payette.services import (
    assemble_t4_documents,
    generate_t4_amendment_xml,
    generate_t4_slips_pdf,
    generate_t4_summary_pdf,
    generate_t4_xml,
    get_employee,
    list_t4_slips,
    refresh_t4_slips,
    set_eligible_psw_income,
    set_fisher_amounts,
    set_pension_adjustment,
    set_report_type,
)
from payette.services.output_service import (
    MAX_OTHER_INFORMATION_PER_SLIP,
    OTHER_INFORMATION_LABELS,
    T4SlipData,
    generate_rl1_pdf,
    generate_rl1_summary_pdf,
    generate_rl1_xml,
)
from payette.ui import help_text
from payette.ui.event_bus import get_event_bus
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns
from payette.ui.widgets.money_field import MoneyField
from payette.ui.workers import Worker, cancel_workers

_logger = get_logger("payette.ui.yearend_view")

_HEADERS: tuple[str, ...] = (
    "Employee",
    "Province",
    "Report type",
    "Box 14 (income)",
    "Box 22 (tax)",
    "Box 16 (CPP)",
    "Box 16A (CPP2)",
    # Quebec QPP/QPP2 — non-zero only on a QC slip (CPP/QPP are
    # mutually exclusive per slip).
    "Box 17 (QPP)",
    "Box 17A (QPP2)",
    "Box 18 (EI)",
    "Box 24 (EI insurable)",
    "Box 26 (CPP pensionable)",
    "Box 44 (union)",
    "Box 46 (charitable)",
    # Quebec QPIP — non-zero only on a QC slip.
    "Box 55 (QPIP)",
    "Box 56 (QPIP insurable)",
    "Box 52 (PA — editable)",
    "Code 96 (PSW — editable)",
)

# The editable columns: box 52 (pension adjustment) and Other Information code 96
# (eligible personal support worker income) are operator-supplied.
_PA_COLUMN = len(_HEADERS) - 2
_PSW_COLUMN = len(_HEADERS) - 1

# Item-data roles carrying the slip identity on the row's first item, so a PA save
# targets the exact per-province slip.
_EMPLOYEE_ID_ROLE = int(Qt.ItemDataRole.UserRole)
_PROVINCE_ROLE = int(Qt.ItemDataRole.UserRole) + 1
_SEQUENCE_ROLE = int(Qt.ItemDataRole.UserRole) + 2
_BOX14_ROLE = int(Qt.ItemDataRole.UserRole) + 3


class YearEndView(WorkspacePanel):
    """Modeless workspace panel listing a year's T4 slips with generate actions."""

    PANEL_ID = "yearend_t4"
    PANEL_TITLE = "Year-End — T4 Slips & XML"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        tax_year: int | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the year selector, slip table, and generate actions.

        Args:
            parent: Optional parent widget.
            tax_year: The tax year to show first; defaults to the previous year
                (year-end filings cover the year just ended).
            db_path: Optional database target. Defaults to the configured database.
        """
        super().__init__(parent, db_path=db_path)
        self._active_workers: list[Worker] = []
        self.resize(900, 480)

        default_year = tax_year if tax_year is not None else date.today().year - 1
        self.year_spin = QSpinBox()
        self.year_spin.setRange(2000, 2100)
        self.year_spin.setValue(default_year)
        self.year_spin.setToolTip(help_text.YEAR_END["year"])
        self.year_spin.valueChanged.connect(lambda _value: self.reload())

        selectors = QHBoxLayout()
        selectors.addWidget(QLabel("Tax year:"))
        selectors.addWidget(self.year_spin)
        selectors.addStretch(1)
        self.recompute_button = QPushButton("Recompute Slips")
        self.recompute_button.clicked.connect(self._on_recompute)
        selectors.addWidget(self.recompute_button)
        self.save_pa_button = QPushButton("Save Editable Boxes")
        self.save_pa_button.setToolTip(
            "Persist the edited box-52 pension adjustments (dollars only) and code 96 "
            "eligible personal support worker income. Both are preserved when the slips "
            "are recomputed."
        )
        self.save_pa_button.clicked.connect(self._on_save_pension_adjustments)
        selectors.addWidget(self.save_pa_button)
        self.other_info_button = QPushButton("Other Information")
        self.other_info_button.setToolTip(
            "Show the taxable-benefit Other Information codes (e.g. 34 automobile, 30 "
            "housing/board & lodging) reported on each slip. Needs the employer profile "
            "and the CRA edition for the tax year."
        )
        self.other_info_button.clicked.connect(self._on_load_other_information)
        selectors.addWidget(self.other_info_button)
        self.fisher_button = QPushButton("Fisher Amounts…")
        self.fisher_button.setToolTip(
            "Enter a self-employed fisher's gross income (Other Information code 78) and "
            "type (79 net partnership / 80 shareperson) for the selected slip. Only for an "
            "employee coded box-29 = 17; preserved when the slips are recomputed."
        )
        self.fisher_button.clicked.connect(self._on_edit_fisher_amounts)
        selectors.addWidget(self.fisher_button)
        self.amend_button = QPushButton("Amend / Cancel…")
        self.amend_button.setToolTip(
            "Mark T4 slips amended (A) or cancelled (C) for a correction already filed "
            "with the CRA, with an optional note. The amendment-only submission is "
            "generated separately and never mixes original slips (RC4120)."
        )
        self.amend_button.clicked.connect(self._on_edit_amendments)
        selectors.addWidget(self.amend_button)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        self._model.setHeaderData(
            _PSW_COLUMN,
            Qt.Orientation.Horizontal,
            help_text.YEAR_END["psw_income"],
            Qt.ItemDataRole.ToolTipRole,
        )
        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        # Only the box-52 (PA) cell is editable; every other item clears its edit
        # flag in :meth:`_append_row`, so double-click editing hits box 52 only.
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked)
        self.table.verticalHeader().setVisible(False)
        # ~18 box columns: make them operator-resizable, left-align the headers so a
        # narrow column shows the start of its label, and size to content after each
        # load so the table scrolls horizontally rather than squeezing.
        configure_table(self.table)

        self.slips_pdf_button = QPushButton("T4 Slips PDF…")
        self.summary_pdf_button = QPushButton("T4 Summary PDF…")
        self.xml_button = QPushButton("CRA Filing XML…")
        self.amendment_xml_button = QPushButton("Amendment XML…")
        self.amendment_xml_button.setToolTip(
            "Generate the amendment-only CRA submission (amended summary + only the "
            "slips marked A/C). Fails if no slip is marked amended or cancelled."
        )
        # Quebec RL-1 (Relevé 1) — filed with Revenu Québec in addition to the T4
        # for a Quebec employee. Element names are PROVISIONAL until
        # the RQ partner XSD is vendored.
        self.rl1_xml_button = QPushButton("RL-1 (Quebec) XML…")
        self.rl1_xml_button.setToolTip(
            "Generate the Quebec RL-1 slips + Sommaire XML (Revenu Québec), assembled "
            "from the stored QC slips. Only for a Quebec employee; the XML element "
            "names are provisional until the RQ partner schema is vendored. Upload the "
            "file to Revenu Québec yourself — Payette never submits."
        )
        # Human/employee copy of the RL-1 — a facsimile of the RQ RL-1 slip +
        # RLZ-1.S Sommaire. The XML above is the machine filing.
        self.rl1_pdf_button = QPushButton("RL-1 (Quebec) PDF…")
        self.rl1_pdf_button.setToolTip(
            "Generate the Quebec RL-1 slips + Sommaire PDF (a facsimile of the Revenu "
            "Québec forms) to hand to the employee. Only for a Quebec employee; the RL-1 "
            "XML remains the machine filing you upload to Revenu Québec."
        )
        # RL-1 Sommaire (RLZ-1.S) — the Quebec parallel to the T4 Summary: employer
        # identity, the online-slip count, and the line-17 annual totals.
        self.rl1_summary_pdf_button = QPushButton("RL-1 Sommaire (RLZ-1.S) PDF…")
        self.rl1_summary_pdf_button.setToolTip(
            "Generate the Quebec RL-1 Sommaire (RLZ-1.S) PDF — the summary of source "
            "deductions and employer contributions (employer identity, online-slip count, "
            "and the line-17 annual totals). Fills the official Revenu Québec form when "
            "supplied, else a facsimile. Only for a Quebec employer; upload it to Revenu "
            "Québec yourself."
        )
        self.slips_pdf_button.clicked.connect(self._on_generate_slips_pdf)
        self.summary_pdf_button.clicked.connect(self._on_generate_summary_pdf)
        self.xml_button.clicked.connect(self._on_generate_xml)
        self.amendment_xml_button.clicked.connect(self._on_generate_amendment_xml)
        self.rl1_xml_button.clicked.connect(self._on_generate_rl1_xml)
        self.rl1_pdf_button.clicked.connect(self._on_generate_rl1_pdf)
        self.rl1_summary_pdf_button.clicked.connect(self._on_generate_rl1_summary_pdf)

        actions = QHBoxLayout()
        actions.addWidget(self.slips_pdf_button)
        actions.addWidget(self.summary_pdf_button)
        actions.addWidget(self.xml_button)
        actions.addWidget(self.amendment_xml_button)
        actions.addWidget(self.rl1_xml_button)
        actions.addWidget(self.rl1_pdf_button)
        actions.addWidget(self.rl1_summary_pdf_button)
        actions.addStretch(1)

        # Taxable-benefit Other Information panel. Populated on demand
        # by the "Other Information" action; hidden work (assemble) runs on a worker.
        self.other_info_group = QGroupBox("Taxable-benefit Other Information")
        self.other_info_label = QLabel(
            "Click “Other Information” to list each slip's taxable-benefit codes "
            "(box 14 breakdown) and any Other Information overflow (continuation slip)."
        )
        self.other_info_label.setWordWrap(True)
        self.other_info_label.setTextFormat(Qt.TextFormat.RichText)
        other_info_layout = QVBoxLayout(self.other_info_group)
        other_info_layout.addWidget(self.other_info_label)

        self._note = QLabel(
            "Slips draw from finalized native and imported lines. Recompute and generation "
            "need the CRA edition for the tax year downloaded (for the box 24/26 caps). Upload "
            "the XML yourself via CRA Internet File Transfer — Payette never submits."
        )
        self._note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(selectors)
        layout.addWidget(self.table)
        layout.addLayout(actions)
        layout.addWidget(self.other_info_group)
        layout.addWidget(self._note)

        self.reload()

    @property
    def tax_year(self) -> int:
        """The currently selected tax year."""
        return self.year_spin.value()

    def refresh(self) -> None:
        """Reload the stored slips for the selected year (the panel refresh)."""
        self.reload()

    def teardown(self) -> None:
        """Cancel and detach in-flight recompute/generation workers before close."""
        cancel_workers(self._active_workers)
        self._active_workers.clear()

    def reload(self) -> None:
        """Reload the stored T4 slips for the selected year into the table."""
        self._model.removeRows(0, self._model.rowCount())
        # Keep the loaded slips keyed by identity so the fisher dialog can prefill
        # the stored gross/type for the selected row.
        self._slips_by_key: dict[tuple[int, str, int], T4Slip] = {}
        for slip in list_t4_slips(self.tax_year, db_path=self._db_path):
            self._slips_by_key[(slip.employee_id, slip.province_of_employment, slip.sequence)] = (
                slip
            )
            self._append_row(slip)
        fit_table_columns(self.table)
        # The stored OI is not in ``t4_slip`` (it derives from ``pay_benefit``); reset
        # the panel so it never shows another year's benefits until reloaded on demand.
        self.other_info_label.setText(
            "Click “Other Information” to list each slip's taxable-benefit codes "
            "(box 14 breakdown) and any Other Information overflow (continuation slip)."
        )

    def _employee_label(self, employee_id: int) -> str:
        """Return a ``Surname, Given (number)`` label for a slip's employee."""
        employee = get_employee(employee_id, db_path=self._db_path)
        if employee is None:  # pragma: no cover - a slip always has an employee
            return f"Employee {employee_id}"
        return f"{employee.last_name}, {employee.first_name} ({employee.employee_number})"

    def _append_row(self, slip: T4Slip) -> None:
        """Append one T4 slip row; the box-52 (PA) and code-96 cells are editable."""

        def amount(value: Decimal) -> QStandardItem:
            item = QStandardItem(f"{value:,.2f}")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            return item

        def text(value: str) -> QStandardItem:
            item = QStandardItem(value)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            return item

        label_item = QStandardItem(self._employee_label(slip.employee_id))
        label_item.setFlags(label_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        # Carry the full slip identity on the row's first item so Save targets the
        # exact per-province slip.
        label_item.setData(slip.employee_id, _EMPLOYEE_ID_ROLE)
        label_item.setData(slip.province_of_employment, _PROVINCE_ROLE)
        label_item.setData(slip.sequence, _SEQUENCE_ROLE)
        label_item.setData(str(slip.box_14_employment_income), _BOX14_ROLE)

        pa_item = QStandardItem(f"{slip.box_52_pension_adjustment:,.2f}")
        pa_item.setFlags(pa_item.flags() | Qt.ItemFlag.ItemIsEditable)

        psw_item = QStandardItem(f"{slip.eligible_psw_income:,.2f}")
        psw_item.setFlags(psw_item.flags() | Qt.ItemFlag.ItemIsEditable)

        report_type_labels = {"O": "O — original", "A": "A — amended", "C": "C — cancelled"}
        row = [
            label_item,
            text(slip.province_of_employment),
            text(report_type_labels.get(slip.report_type_code, slip.report_type_code)),
            amount(slip.box_14_employment_income),
            amount(slip.box_22_income_tax),
            amount(slip.box_16_employee_cpp),
            amount(slip.box_16a_employee_cpp2),
            amount(slip.box_17_employee_qpp),
            amount(slip.box_17a_employee_qpp2),
            amount(slip.box_18_employee_ei),
            amount(slip.box_24_ei_insurable),
            amount(slip.box_26_cpp_pensionable),
            amount(slip.box_44_union_dues),
            amount(slip.box_46_charitable_donations),
            amount(slip.box_55_qpip_premiums),
            amount(slip.box_56_qpip_insurable),
            pa_item,
            psw_item,
        ]
        self._model.appendRow(row)

    # ── Actions ──────────────────────────────────────────────────────────────

    def _on_recompute(self) -> None:
        """Recompute and persist the year's slips on a worker, then reload."""
        year = self.tax_year
        self.statusMessage(f"Recomputing {year} T4 slips…")
        self._start_worker(
            lambda: refresh_t4_slips(year, db_path=self._db_path),
            artifact="T4 slips",
            on_success=lambda _result: self._on_recompute_done(),
        )

    def _on_recompute_done(self) -> None:
        """Reload the table after a successful recompute."""
        self.reload()
        self.statusMessage(f"{self.tax_year} T4 slips recomputed.")
        get_event_bus().year_end_changed.emit()
        QMessageBox.information(
            self, "Year-End", f"Recomputed {self._model.rowCount()} T4 slip(s) for {self.tax_year}."
        )

    def _on_save_pension_adjustments(self) -> None:
        """Persist each row's edited box-52 pension adjustment and code 96 amount.

        Reads the (editable) PA cell for every slip, validates it as a whole-dollar
        non-negative amount, and stores it via
        :func:`payette.services.set_pension_adjustment`. Reports the first invalid
        cell rather than saving a partial set, and reloads on success.
        """
        year = self.tax_year
        updates: list[tuple[int, str, int, Decimal, Decimal]] = []
        for row in range(self._model.rowCount()):
            id_item = self._model.item(row, 0)
            employee_id = id_item.data(_EMPLOYEE_ID_ROLE)
            province = id_item.data(_PROVINCE_ROLE)
            sequence = id_item.data(_SEQUENCE_ROLE)
            raw = (self._model.item(row, _PA_COLUMN).text() or "").strip().replace(",", "")
            try:
                amount = parse_money(raw or "0")
            except (ValueError, ArithmeticError):
                QMessageBox.warning(
                    self,
                    "Pension adjustment",
                    f"Row {row + 1}: {raw!r} is not a valid amount.",
                )
                return
            raw_psw = (self._model.item(row, _PSW_COLUMN).text() or "").strip().replace(",", "")
            try:
                psw_amount = parse_money(raw_psw or "0")
            except (ValueError, ArithmeticError):
                QMessageBox.warning(
                    self,
                    "Code 96",
                    f"Row {row + 1}: {raw_psw!r} is not a valid amount.",
                )
                return
            box_14 = Decimal(str(id_item.data(_BOX14_ROLE) or "0"))
            if psw_amount < 0 or psw_amount > box_14:
                QMessageBox.warning(
                    self,
                    "Code 96",
                    f"Row {row + 1} ({id_item.text()}): code 96 must be between 0 and "
                    f"box 14 ({box_14}).",
                )
                return
            updates.append((int(employee_id), str(province), int(sequence), amount, psw_amount))

        try:
            for employee_id, province, sequence, amount, psw_amount in updates:
                set_pension_adjustment(
                    year,
                    employee_id,
                    province,
                    amount,
                    sequence=sequence,
                    db_path=self._db_path,
                )
                set_eligible_psw_income(
                    year,
                    employee_id,
                    province,
                    psw_amount,
                    sequence=sequence,
                    db_path=self._db_path,
                )
        except Exception as exc:
            QMessageBox.warning(self, "Year-End", f"Could not save: {exc}")
            self.reload()
            return

        self.reload()
        self.statusMessage(f"Saved pension adjustments for {year}.")
        get_event_bus().year_end_changed.emit()

    def _on_edit_fisher_amounts(self) -> None:
        """Enter self-employed-fisher Other Information for the selected slip.

        Opens a small dialog to set the fisher's gross income (Other Information
        code 78) and type (79 net partnership / 80 shareperson) for the selected
        per-province slip, then persists them via
        :func:`payette.services.set_fisher_amounts`. Codes 79/80 report box 24 and
        are derived at filing (RC4120); the values survive a later recompute.
        """
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            QMessageBox.information(
                self, "Fisher amounts", "Select a slip row first (self-employed fishers only)."
            )
            return
        id_item = self._model.item(indexes[0].row(), 0)
        employee_id = int(id_item.data(_EMPLOYEE_ID_ROLE))
        province = str(id_item.data(_PROVINCE_ROLE))
        sequence = int(id_item.data(_SEQUENCE_ROLE))
        slip = self._slips_by_key.get((employee_id, province, sequence))
        dialog = _FisherAmountsDialog(
            self,
            employee_label=id_item.text(),
            gross_income=None if slip is None else slip.fisher_gross_income,
            fisher_type=None if slip is None else slip.fisher_type,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            gross, ftype = dialog.result_values()
            set_fisher_amounts(
                self.tax_year,
                employee_id,
                province,
                gross_income=gross,
                fisher_type=ftype,
                sequence=sequence,
                db_path=self._db_path,
            )
        except Exception as exc:  # surface any save failure to the operator
            QMessageBox.warning(self, "Fisher amounts", f"Could not save: {exc}")
            return
        self.reload()
        self.statusMessage(f"Saved fisher amounts for {self.tax_year}.")
        get_event_bus().year_end_changed.emit()

    def _on_generate_slips_pdf(self) -> None:
        """Generate the T4 slip PDFs to an operator-chosen path."""
        path = self._ask_save_path("Save T4 slips", f"t4_slips_{self.tax_year}.pdf")
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4_slips_pdf(year, path, db_path=self._db_path),
            artifact="T4 slips",
            open_path=path,
        )

    def _on_generate_summary_pdf(self) -> None:
        """Generate the T4 Summary PDF to an operator-chosen path."""
        path = self._ask_save_path("Save T4 Summary", f"t4_summary_{self.tax_year}.pdf")
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4_summary_pdf(year, path, db_path=self._db_path),
            artifact="T4 Summary",
            open_path=path,
        )

    def _on_generate_xml(self) -> None:
        """Generate the CRA T4 filing XML to an operator-chosen path."""
        path = self._ask_save_path(
            "Save CRA T4 XML",
            f"t4_return_{self.tax_year}.xml",
            file_filter="XML files (*.xml);;All files (*)",
        )
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4_xml(year, path, db_path=self._db_path),
            artifact="CRA T4 XML",
            open_path=path,
        )

    def _on_edit_amendments(self) -> None:
        """Mark the year's slips amended/cancelled (RC4120).

        Opens a dialog listing every stored slip with a report-type combo (original
        / amended / cancelled) and an optional note, then persists each via
        :func:`payette.services.set_report_type`. The marks survive a later
        recompute; the amendment-only submission is generated with *Amendment XML…*.
        """
        slips = list_t4_slips(self.tax_year, db_path=self._db_path)
        if not slips:
            QMessageBox.information(
                self,
                "Amend / Cancel",
                f"No T4 slips for {self.tax_year}. Recompute the slips first.",
            )
            return
        rows = [
            (
                slip.employee_id,
                slip.province_of_employment,
                slip.sequence,
                self._employee_label(slip.employee_id),
                slip.report_type_code,
                slip.amendment_note or "",
            )
            for slip in slips
        ]
        dialog = _AmendmentDialog(self, rows=rows, tax_year=self.tax_year)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            for employee_id, province, sequence, code, note in dialog.result_values():
                set_report_type(
                    self.tax_year,
                    employee_id,
                    province,
                    code,
                    amendment_note=note,
                    sequence=sequence,
                    db_path=self._db_path,
                )
        except Exception as exc:  # surface any save failure to the operator
            QMessageBox.warning(self, "Amend / Cancel", f"Could not save: {exc}")
            self.reload()
            return
        self.reload()
        self.statusMessage(f"Saved amended/cancelled marks for {self.tax_year}.")
        get_event_bus().year_end_changed.emit()

    def _on_generate_amendment_xml(self) -> None:
        """Generate the amendment-only CRA T4 XML to an operator-chosen path."""
        path = self._ask_save_path(
            "Save CRA T4 amendment XML",
            f"t4_amendment_{self.tax_year}.xml",
            file_filter="XML files (*.xml);;All files (*)",
        )
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4_amendment_xml(year, path, db_path=self._db_path),
            artifact="CRA T4 amendment XML",
            open_path=path,
        )

    def _on_generate_rl1_xml(self) -> None:
        """Generate the Quebec RL-1 slips + Sommaire XML to an operator path.

        Assembled from the stored QC slips on a worker thread; only a Quebec
        employee gets an RL-1. Failures (no employer, no Quebec slips, a
        refuse-to-file guard) surface through the shared worker-error path. The
        operator uploads the file to Revenu Québec — Payette never submits.
        """
        path = self._ask_save_path(
            "Save Revenu Québec RL-1 XML",
            f"rl1_return_{self.tax_year}.xml",
            file_filter="XML files (*.xml);;All files (*)",
        )
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_rl1_xml(year, path, db_path=self._db_path),
            artifact="Revenu Québec RL-1 XML",
            open_path=path,
        )

    def _on_generate_rl1_pdf(self) -> None:
        """Generate the Quebec RL-1 slips + Sommaire PDF (facsimile) to a path.

        The human/employee copy: a facsimile of the Revenu Québec RL-1 slip and
        RLZ-1.S Sommaire, assembled from the stored QC slips on a worker thread.
        Only a Quebec employee gets an RL-1; failures surface through the shared
        worker-error path. The RL-1 XML remains the machine filing.
        """
        path = self._ask_save_path(
            "Save Revenu Québec RL-1 PDF",
            f"rl1_slips_{self.tax_year}.pdf",
        )
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_rl1_pdf(year, path, db_path=self._db_path),
            artifact="Revenu Québec RL-1 PDF",
            open_path=path,
        )

    def _on_generate_rl1_summary_pdf(self) -> None:
        """Generate the Quebec RL-1 Sommaire (RLZ-1.S) PDF to a path.

        The Quebec parallel to the T4 Summary: the year's employer identity,
        online-slip count, and line-17 annual totals, assembled from the stored QC
        slips on a worker thread. Fills the operator's official RLZ-1.S when
        supplied, else a facsimile. Only a Quebec employer has an RL-1 Sommaire;
        failures surface through the shared worker-error path. The operator files
        it with Revenu Québec themselves.
        """
        path = self._ask_save_path(
            "Save Revenu Québec RL-1 Sommaire PDF",
            f"rlz1s_summary_{self.tax_year}.pdf",
        )
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_rl1_summary_pdf(year, path, db_path=self._db_path),
            artifact="Revenu Québec RL-1 Sommaire PDF",
            open_path=path,
        )

    def _on_load_other_information(self) -> None:
        """Assemble the year's slips on a worker and surface their Other Information.

        Runs :func:`payette.services.assemble_t4_documents` (needs the employer
        profile and the year's CRA edition — the same inputs the T4 documents need)
        off the GUI thread, then renders each slip's taxable-benefit codes and any
        overflow into the panel. Failures (no employer, no slips, maximums
        unavailable) surface through the shared worker-error path.
        """
        year = self.tax_year
        self.statusMessage(f"Loading {year} Other Information…")
        self._start_worker(
            lambda: assemble_t4_documents(year, db_path=self._db_path),
            artifact="Other Information",
            on_success=self._on_other_information_loaded,
        )

    def _on_other_information_loaded(self, result: object) -> None:
        """Render the assembled slips' Other Information into the panel."""
        slip_data, _summary = cast("tuple[list[T4SlipData], object]", result)
        self._populate_other_information(slip_data)
        self.statusMessage(f"Loaded {self.tax_year} Other Information.")

    def _populate_other_information(self, slip_data: list[T4SlipData]) -> None:
        """Render each slip's taxable-benefit codes, flagging any overflow slip.

        A slip carrying more than :data:`MAX_OTHER_INFORMATION_PER_SLIP` codes is
        what makes the CRA XML emit an extra continuation slip (more XML slips than
        distinct employee slips), so that condition is flagged honestly here rather
        than fabricated — with the two shipped benefit types it does not arise.
        """
        rows: list[str] = []
        overflow_present = False
        for data in slip_data:
            if not data.other_information:
                continue
            parts = [
                f"code {info.code} — {OTHER_INFORMATION_LABELS.get(info.code, 'Other')}: "
                f"{info.amount:,.2f}"
                for info in data.other_information
            ]
            row = f"<b>{data.employee_name}</b> ({data.province_of_employment}): " + "; ".join(
                parts
            )
            if len(data.other_information) > MAX_OTHER_INFORMATION_PER_SLIP:
                overflow_present = True
                row += " <i>— continuation slip (Other Information overflow)</i>"
            rows.append(row)

        if not rows:
            self.other_info_label.setText(
                f"No taxable-benefit Other Information reported for {self.tax_year}."
            )
            return
        header = ""
        if overflow_present:
            header = (
                "<p><b>Note:</b> a slip exceeds "
                f"{MAX_OTHER_INFORMATION_PER_SLIP} Other Information codes; a continuation "
                "slip is filed for the overflow.</p>"
            )
        self.other_info_label.setText(header + "<br/>".join(rows))

    # ── Worker plumbing ──────────────────────────────────────────────────────

    def _ask_save_path(
        self, caption: str, default_name: str, *, file_filter: str = "PDF files (*.pdf)"
    ) -> str | None:
        """Show a save dialog and return the chosen path, or ``None`` if cancelled."""
        path, _ = QFileDialog.getSaveFileName(self, caption, default_name, file_filter)
        return path or None

    def _start_worker(
        self,
        fn: object,
        *,
        artifact: str,
        on_success: object,
    ) -> None:
        """Run ``fn`` on a worker thread, routing success/error to the GUI thread."""
        worker = Worker(fn)  # type: ignore[arg-type]
        worker.signals.finished.connect(
            lambda result, w=worker: self._on_worker_finished(w, artifact, on_success, result)
        )
        worker.signals.error.connect(
            lambda message, w=worker: self._on_worker_error(w, artifact, message)
        )
        self._active_workers.append(worker)
        QThreadPool.globalInstance().start(worker)

    def _start_output_worker(self, fn: object, *, artifact: str, open_path: str) -> None:
        """Run an output generator on a worker, offering to open the file on success."""
        self.statusMessage(f"Generating {artifact.lower()}…")
        self._start_worker(
            fn,
            artifact=artifact,
            on_success=lambda _result: self._offer_open(artifact, open_path),
        )

    def _on_worker_finished(
        self, worker: Worker, artifact: str, on_success: object, result: object
    ) -> None:
        """Drop the finished worker and invoke its success callback."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        if callable(on_success):
            on_success(result)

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


class _FisherAmountsDialog(QDialog):
    """Enter a self-employed fisher's Other Information (codes 78/79/80, RC4120).

    Collects the operator-entered gross income (code 78) and the fisher type
    (net partnership → code 79, or shareperson → code 80). Codes 79/80 report the
    same amount as box 24 and are derived at filing, so they are not entered here.
    Leaving the gross blank and the type at "— none —" clears the fisher amounts.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        employee_label: str,
        gross_income: Decimal | None,
        fisher_type: int | None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Fisher Amounts — T4 box 29 code 17")
        self.setModal(True)

        self.gross_field = MoneyField()
        self.gross_field.setToolTip(help_text.YEAR_END["fisher_gross"])
        if gross_income is not None:
            self.gross_field.set_value(gross_income)
        self.type_combo = QComboBox()
        self.type_combo.addItem("— none —", None)
        self.type_combo.addItem("1 — Net partnership (code 79)", 1)
        self.type_combo.addItem("2 — Shareperson (code 80)", 2)
        self.type_combo.setToolTip(help_text.YEAR_END["fisher_type"])
        if fisher_type is not None:
            index = self.type_combo.findData(fisher_type)
            if index >= 0:
                self.type_combo.setCurrentIndex(index)

        form = QFormLayout()
        form.addRow(QLabel(employee_label))
        form.addRow("Gross income (code 78)", self.gross_field)
        form.addRow("Fisher type", self.type_combo)

        note = QLabel(
            "Codes 79/80 report the same amount as box 24 (EI insurable) and are filled "
            "automatically. Fishing income is not reported in box 14 (RC4120)."
        )
        note.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def result_values(self) -> tuple[Decimal | None, int | None]:
        """Return the entered ``(gross_income, fisher_type)``.

        An empty gross field yields ``(None, None)`` (clear the fisher amounts);
        otherwise the parsed gross and the selected type. Validation that the two
        agree (both set or both cleared) is enforced by
        :func:`payette.services.set_fisher_amounts`.
        """
        raw = (self.gross_field.text() or "").strip()
        if not raw:
            return None, None
        return self.gross_field.value(), self.type_combo.currentData()


class _AmendmentDialog(QDialog):
    """Mark a year's T4 slips original / amended / cancelled (RC4120).

    Lists every stored slip with a report-type combo (``O`` original, ``A``
    amended, ``C`` cancelled) and an optional amendment-note field. The marks feed
    the separate amendment-only submission (which never mixes original slips); the
    note is joined into the summary's ``fileramendmentnote``.
    """

    _CHOICES: tuple[tuple[str, str], ...] = (
        ("O — original", "O"),
        ("A — amended", "A"),
        ("C — cancelled", "C"),
    )

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        rows: list[tuple[int, str, int, str, str, str]],
        tax_year: int,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Amend / Cancel T4 Slips — {tax_year}")
        self.setModal(True)
        self.resize(640, 420)

        # (employee_id, province, sequence, combo, note_field) per slip row.
        self._rows: list[tuple[int, str, int, QComboBox, QLineEdit]] = []

        form = QFormLayout()
        for employee_id, province, sequence, label, code, note in rows:
            combo = QComboBox()
            for text_label, value in self._CHOICES:
                combo.addItem(text_label, value)
            index = combo.findData(code)
            if index >= 0:
                combo.setCurrentIndex(index)
            combo.setToolTip(help_text.YEAR_END["amendment_report_type"])
            note_field = QLineEdit(note)
            note_field.setPlaceholderText("Amendment note (optional)")
            note_field.setMaxLength(2000)
            note_field.setToolTip(help_text.YEAR_END["amendment_note"])
            line = QHBoxLayout()
            line.addWidget(combo)
            line.addWidget(note_field, 1)
            container = QWidget()
            container.setLayout(line)
            form.addRow(f"{label} — {province}", container)
            self._rows.append((employee_id, province, sequence, combo, note_field))

        form_host = QWidget()
        form_host.setLayout(form)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(form_host)

        hint = QLabel(
            "Mark a slip amended (A) or cancelled (C) only after correcting the pay data "
            "and recomputing. The amendment-only submission (Amendment XML…) never mixes "
            "original slips (RC4120)."
        )
        hint.setWordWrap(True)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(scroll)
        layout.addWidget(hint)
        layout.addWidget(buttons)

    def result_values(self) -> list[tuple[int, str, int, str, str]]:
        """Return the entered ``(employee_id, province, sequence, code, note)`` rows.

        The note is passed through verbatim (stripped/blank-dropped by the service);
        an original (``"O"``) slip's note is cleared there.
        """
        return [
            (
                employee_id,
                province,
                sequence,
                str(combo.currentData()),
                (note_field.text() or "").strip(),
            )
            for employee_id, province, sequence, combo, note_field in self._rows
        ]
