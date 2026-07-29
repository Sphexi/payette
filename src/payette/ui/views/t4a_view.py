# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""The year-end T4A view.

A modeless workspace panel managing a tax year's **T4A** slips (*Statement of Pension,
Retirement, Annuity, and Other Income*) — one row per recipient — and generating
the three year-end artifacts: the T4A slip PDFs, the T4A Summary PDF, and the CRA
filing XML (``Submission → T619 + T4A → T4ASlip* + T4ASummary``).

Unlike the T4 view, a **T4A recipient is not a payroll employee**: it is a
pensioner or self-employed payee (fees for services / self-employed commissions),
so each slip is **operator-entered** here (add / edit / delete), transcribed as
filed. Generation runs on a :class:`~payette.ui.workers.Worker` thread so
the window stays responsive; the operator uploads the XML themselves — the app
never submits.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import Qt, QThreadPool, QUrl
from PySide6.QtGui import QDesktopServices, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from payette.logging import get_logger
from payette.models.t4a import RECIPIENT_BUSINESS, RECIPIENT_INDIVIDUAL, T4ASlip
from payette.services import (
    create_t4a_slip,
    delete_t4a_slip,
    generate_t4a_slips_pdf,
    generate_t4a_summary_pdf,
    generate_t4a_xml,
    list_t4a_slips,
    update_t4a_slip,
)
from payette.ui import help_text
from payette.ui.event_bus import get_event_bus
from payette.ui.panels.base import WorkspacePanel
from payette.ui.table_utils import configure_table, fit_table_columns
from payette.ui.widgets.money_field import MoneyField
from payette.ui.workers import Worker, cancel_workers

_logger = get_logger("payette.ui.t4a_view")

_HEADERS: tuple[str, ...] = (
    "Recipient",
    "Type",
    "Box 016 (pension)",
    "Box 018 (lump-sum)",
    "Box 020 (commissions)",
    "Box 022 (tax)",
    "Box 024 (annuities)",
    "Box 048 (fees)",
)

# Item-data role carrying the slip's database id on the row's first item.
_SLIP_ID_ROLE = int(Qt.ItemDataRole.UserRole)


class T4AView(WorkspacePanel):
    """Modeless workspace panel listing/editing a year's T4A slips with generate actions."""

    PANEL_ID = "t4a"
    PANEL_TITLE = "Year-End — T4A Slips & XML"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        tax_year: int | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        """Build the year selector, slip table, edit actions, and generate actions."""
        super().__init__(parent, db_path=db_path)
        self._active_workers: list[Worker] = []
        self.resize(880, 460)

        default_year = tax_year if tax_year is not None else date.today().year - 1
        self.year_spin = QSpinBox()
        self.year_spin.setRange(2000, 2100)
        self.year_spin.setValue(default_year)
        self.year_spin.setToolTip(help_text.T4A["year"])
        self.year_spin.valueChanged.connect(lambda _value: self.reload())

        selectors = QHBoxLayout()
        selectors.addWidget(QLabel("Tax year:"))
        selectors.addWidget(self.year_spin)
        selectors.addStretch(1)
        self.add_button = QPushButton("Add T4A…")
        self.add_button.clicked.connect(self._on_add)
        self.edit_button = QPushButton("Edit…")
        self.edit_button.clicked.connect(self._on_edit)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self._on_delete)
        selectors.addWidget(self.add_button)
        selectors.addWidget(self.edit_button)
        selectors.addWidget(self.delete_button)

        self._model = QStandardItemModel(self)
        self._model.setHorizontalHeaderLabels(list(_HEADERS))
        self.table = QTableView()
        self.table.setModel(self._model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.doubleClicked.connect(lambda _index: self._on_edit())
        self.table.verticalHeader().setVisible(False)
        # Operator-resizable, left-aligned, content-sized box columns.
        configure_table(self.table)

        self.slips_pdf_button = QPushButton("T4A Slips PDF…")
        self.summary_pdf_button = QPushButton("T4A Summary PDF…")
        self.xml_button = QPushButton("CRA Filing XML…")
        self.slips_pdf_button.clicked.connect(self._on_generate_slips_pdf)
        self.summary_pdf_button.clicked.connect(self._on_generate_summary_pdf)
        self.xml_button.clicked.connect(self._on_generate_xml)

        actions = QHBoxLayout()
        actions.addWidget(self.slips_pdf_button)
        actions.addWidget(self.summary_pdf_button)
        actions.addWidget(self.xml_button)
        actions.addStretch(1)

        self._note = QLabel(
            "T4A slips are entered here (a T4A recipient is not a payroll employee). "
            "Generate the slips/summary PDFs and the CRA XML, then upload the XML yourself "
            "via CRA Internet File Transfer — Payette never submits. Box 048 (fees for "
            "services) is the most common small-employer T4A."
        )
        self._note.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addLayout(selectors)
        layout.addWidget(self.table)
        layout.addLayout(actions)
        layout.addWidget(self._note)

        self.reload()

    @property
    def tax_year(self) -> int:
        """The currently selected tax year."""
        return self.year_spin.value()

    def refresh(self) -> None:
        """Reload the stored T4A slips for the selected year (the panel refresh)."""
        self.reload()

    def teardown(self) -> None:
        """Cancel and detach in-flight generation workers before close."""
        cancel_workers(self._active_workers)
        self._active_workers.clear()

    def reload(self) -> None:
        """Reload the stored T4A slips for the selected year into the table."""
        self._model.removeRows(0, self._model.rowCount())
        for slip in list_t4a_slips(self.tax_year, db_path=self._db_path):
            self._append_row(slip)
        fit_table_columns(self.table)

    def _append_row(self, slip: T4ASlip) -> None:
        """Append one T4A slip row (read-only)."""

        def amount(value: Decimal) -> QStandardItem:
            item = QStandardItem(f"{value:,.2f}")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            return item

        def text(value: str) -> QStandardItem:
            item = QStandardItem(value)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            return item

        name_item = text(slip.recipient_display_name)
        name_item.setData(slip.id, _SLIP_ID_ROLE)
        type_label = "Business" if slip.recipient_type == RECIPIENT_BUSINESS else "Individual"
        self._model.appendRow(
            [
                name_item,
                text(type_label),
                amount(slip.box_016_pension),
                amount(slip.box_018_lump_sum),
                amount(slip.box_020_self_employed_commissions),
                amount(slip.box_022_income_tax),
                amount(slip.box_024_annuities),
                amount(slip.box_048_fees_for_services),
            ]
        )

    def _selected_slip_id(self) -> int | None:
        """Return the database id of the selected slip row, or ``None``."""
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            return None
        item = self._model.item(indexes[0].row(), 0)
        value = item.data(_SLIP_ID_ROLE)
        return int(value) if value is not None else None

    # ── Edit actions ─────────────────────────────────────────────────────────

    def _on_add(self) -> None:
        """Add a new T4A slip via the entry dialog."""
        dialog = _T4ASlipDialog(self, tax_year=self.tax_year)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            create_t4a_slip(dialog.result_slip(), db_path=self._db_path)
        except Exception as exc:  # surface any validation/save failure
            QMessageBox.warning(self, "Add T4A", f"Could not save the T4A slip:\n{exc}")
            return
        self.reload()
        self.statusMessage(f"Added a T4A slip for {self.tax_year}.")
        get_event_bus().year_end_changed.emit()

    def _on_edit(self) -> None:
        """Edit the selected T4A slip."""
        slip_id = self._selected_slip_id()
        if slip_id is None:
            QMessageBox.information(self, "Edit T4A", "Select a T4A slip row first.")
            return
        existing = next(
            (s for s in list_t4a_slips(self.tax_year, db_path=self._db_path) if s.id == slip_id),
            None,
        )
        if existing is None:  # pragma: no cover - the row came from the same list
            return
        dialog = _T4ASlipDialog(self, tax_year=self.tax_year, slip=existing)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            update_t4a_slip(slip_id, dialog.result_slip(), db_path=self._db_path)
        except Exception as exc:
            QMessageBox.warning(self, "Edit T4A", f"Could not save the T4A slip:\n{exc}")
            return
        self.reload()
        self.statusMessage(f"Updated the T4A slip for {self.tax_year}.")
        get_event_bus().year_end_changed.emit()

    def _on_delete(self) -> None:
        """Delete the selected T4A slip after confirmation."""
        slip_id = self._selected_slip_id()
        if slip_id is None:
            QMessageBox.information(self, "Delete T4A", "Select a T4A slip row first.")
            return
        answer = QMessageBox.question(
            self,
            "Delete T4A",
            "Delete the selected T4A slip? This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_t4a_slip(slip_id, db_path=self._db_path)
        except Exception as exc:
            QMessageBox.warning(self, "Delete T4A", f"Could not delete the T4A slip:\n{exc}")
            return
        self.reload()
        self.statusMessage(f"Deleted a T4A slip for {self.tax_year}.")
        get_event_bus().year_end_changed.emit()

    # ── Generate actions ─────────────────────────────────────────────────────

    def _on_generate_slips_pdf(self) -> None:
        """Generate the T4A slip PDFs to an operator-chosen path."""
        path = self._ask_save_path("Save T4A slips", f"t4a_slips_{self.tax_year}.pdf")
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4a_slips_pdf(year, path, db_path=self._db_path),
            artifact="T4A slips",
            open_path=path,
        )

    def _on_generate_summary_pdf(self) -> None:
        """Generate the T4A Summary PDF to an operator-chosen path."""
        path = self._ask_save_path("Save T4A Summary", f"t4a_summary_{self.tax_year}.pdf")
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4a_summary_pdf(year, path, db_path=self._db_path),
            artifact="T4A Summary",
            open_path=path,
        )

    def _on_generate_xml(self) -> None:
        """Generate the CRA T4A filing XML to an operator-chosen path."""
        path = self._ask_save_path(
            "Save CRA T4A XML",
            f"t4a_return_{self.tax_year}.xml",
            file_filter="XML files (*.xml);;All files (*)",
        )
        if path is None:
            return
        year = self.tax_year
        self._start_output_worker(
            lambda: generate_t4a_xml(year, path, db_path=self._db_path),
            artifact="CRA T4A XML",
            open_path=path,
        )

    # ── Worker plumbing ──────────────────────────────────────────────────────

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
        self.statusMessage(f"{artifact} generated.")
        answer = QMessageBox.question(
            self,
            artifact,
            f"{artifact} saved to:\n{open_path}\n\nOpen it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(open_path))

    def _on_worker_error(self, worker: Worker, artifact: str, message: str) -> None:
        """Report a failed worker task to the operator."""
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        self.statusMessage(f"{artifact} failed.")
        QMessageBox.warning(self, artifact, f"Could not generate {artifact.lower()}:\n{message}")

    def statusMessage(self, message: str) -> None:  # noqa: N802 - Qt-style helper name
        """Show a transient message on the top-level window's status bar, if any.

        As a modeless panel the immediate parent is the ``QMdiSubWindow``, so this
        resolves the top-level window (the main window) to reach its status bar.
        """
        window = self.window()
        status = getattr(window, "statusBar", None)
        if callable(status):
            status().showMessage(message, 5000)


class _T4ASlipDialog(QDialog):
    """Enter or edit one operator-entered T4A slip (recipient identity + amounts).

    The recipient is an **individual** (surname + SIN) or a **business**
    (corporate name + BN); the form shows the fields for the chosen kind. The six
    numbered amount boxes (016/018/020/022/024/048) map to ``t4a.xsd`` (RC4157);
    at least one must be non-zero (enforced by the service). SIN/BN are PII and
    never logged.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        tax_year: int,
        slip: T4ASlip | None = None,
    ) -> None:
        super().__init__(parent)
        self._tax_year = tax_year
        self.setWindowTitle("T4A Slip")
        self.setModal(True)
        self.resize(460, 560)

        self.type_combo = QComboBox()
        self.type_combo.addItem("Individual (SIN)", RECIPIENT_INDIVIDUAL)
        self.type_combo.addItem("Business (BN)", RECIPIENT_BUSINESS)
        self.type_combo.currentIndexChanged.connect(self._on_type_changed)

        self.last_name = QLineEdit()
        self.first_name = QLineEdit()
        self.initial = QLineEdit()
        self.initial.setMaxLength(1)
        self.sin = QLineEdit()
        self.sin.setPlaceholderText("9 digits")
        self.business_name = QLineEdit()
        self.bn = QLineEdit()
        self.bn.setPlaceholderText("000000000RC0001")
        self.account_number = QLineEdit()
        self.account_number.setMaxLength(20)

        self.address_line1 = QLineEdit()
        self.address_line2 = QLineEdit()
        self.city = QLineEdit()
        self.province = QLineEdit()
        self.province.setMaxLength(2)
        self.postal_code = QLineEdit()
        self.country = QLineEdit()

        self.box_016 = MoneyField()
        self.box_018 = MoneyField()
        self.box_020 = MoneyField()
        self.box_022 = MoneyField()
        self.box_024 = MoneyField()
        self.box_048 = MoneyField()

        self.type_combo.setToolTip(help_text.T4A["type"])
        self.last_name.setToolTip(help_text.T4A["last_name"])
        self.first_name.setToolTip(help_text.T4A["first_name"])
        self.initial.setToolTip(help_text.T4A["initial"])
        self.sin.setToolTip(help_text.T4A["sin"])
        self.business_name.setToolTip(help_text.T4A["business_name"])
        self.bn.setToolTip(help_text.T4A["bn"])
        self.account_number.setToolTip(help_text.T4A["account_number"])
        self.address_line1.setToolTip(help_text.T4A["address_line1"])
        self.address_line2.setToolTip(help_text.T4A["address_line2"])
        self.city.setToolTip(help_text.T4A["city"])
        self.province.setToolTip(help_text.T4A["province"])
        self.postal_code.setToolTip(help_text.T4A["postal_code"])
        self.country.setToolTip(help_text.T4A["country"])
        self.box_016.setToolTip(help_text.T4A["box_016"])
        self.box_018.setToolTip(help_text.T4A["box_018"])
        self.box_020.setToolTip(help_text.T4A["box_020"])
        self.box_022.setToolTip(help_text.T4A["box_022"])
        self.box_024.setToolTip(help_text.T4A["box_024"])
        self.box_048.setToolTip(help_text.T4A["box_048"])

        form = QFormLayout()
        form.addRow("Recipient type", self.type_combo)
        form.addRow("Surname", self.last_name)
        form.addRow("Given name", self.first_name)
        form.addRow("Initial", self.initial)
        form.addRow("SIN", self.sin)
        form.addRow("Business name", self.business_name)
        form.addRow("Business number", self.bn)
        form.addRow("Recipient account no.", self.account_number)
        form.addRow("Address line 1", self.address_line1)
        form.addRow("Address line 2", self.address_line2)
        form.addRow("City", self.city)
        form.addRow("Province/State", self.province)
        form.addRow("Postal/ZIP code", self.postal_code)
        form.addRow("Country", self.country)
        form.addRow("Box 016 — Pension/superannuation", self.box_016)
        form.addRow("Box 018 — Lump-sum payments", self.box_018)
        form.addRow("Box 020 — Self-employed commissions", self.box_020)
        form.addRow("Box 022 — Income tax deducted", self.box_022)
        form.addRow("Box 024 — Annuities", self.box_024)
        form.addRow("Box 048 — Fees for services", self.box_048)

        # Keep a handle on the label/field for the identity rows so they can be
        # shown/hidden per recipient type.
        self._labels = {
            "surname": form.labelForField(self.last_name),
            "given": form.labelForField(self.first_name),
            "initial": form.labelForField(self.initial),
            "sin": form.labelForField(self.sin),
            "business_name": form.labelForField(self.business_name),
            "bn": form.labelForField(self.bn),
        }

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

        if slip is not None:
            self._load(slip)
        self._on_type_changed()

    def _on_type_changed(self) -> None:
        """Show only the identity fields relevant to the selected recipient type."""
        is_individual = self.type_combo.currentData() == RECIPIENT_INDIVIDUAL
        for key in ("surname", "given", "initial", "sin"):
            self._set_row_visible(key, is_individual)
            self._field_for(key).setVisible(is_individual)
        for key in ("business_name", "bn"):
            self._set_row_visible(key, not is_individual)
            self._field_for(key).setVisible(not is_individual)

    def _set_row_visible(self, key: str, visible: bool) -> None:
        label = self._labels.get(key)
        if label is not None:
            label.setVisible(visible)

    def _field_for(self, key: str) -> QWidget:
        return {
            "surname": self.last_name,
            "given": self.first_name,
            "initial": self.initial,
            "sin": self.sin,
            "business_name": self.business_name,
            "bn": self.bn,
        }[key]

    def _load(self, slip: T4ASlip) -> None:
        """Populate the form from an existing slip (for editing)."""
        index = self.type_combo.findData(slip.recipient_type)
        if index >= 0:
            self.type_combo.setCurrentIndex(index)
        self.last_name.setText(slip.recipient_last_name or "")
        self.first_name.setText(slip.recipient_first_name or "")
        self.initial.setText(slip.recipient_initial or "")
        self.sin.setText(slip.recipient_sin or "")
        self.business_name.setText(slip.recipient_business_name or "")
        self.bn.setText(slip.recipient_bn or "")
        self.account_number.setText(slip.recipient_account_number or "")
        self.address_line1.setText(slip.address_line1 or "")
        self.address_line2.setText(slip.address_line2 or "")
        self.city.setText(slip.city or "")
        self.province.setText(slip.province or "")
        self.postal_code.setText(slip.postal_code or "")
        self.country.setText(slip.country or "")
        self.box_016.set_value(slip.box_016_pension)
        self.box_018.set_value(slip.box_018_lump_sum)
        self.box_020.set_value(slip.box_020_self_employed_commissions)
        self.box_022.set_value(slip.box_022_income_tax)
        self.box_024.set_value(slip.box_024_annuities)
        self.box_048.set_value(slip.box_048_fees_for_services)

    @staticmethod
    def _text_or_none(field: QLineEdit) -> str | None:
        value = (field.text() or "").strip()
        return value or None

    def result_slip(self) -> T4ASlip:
        """Build a :class:`T4ASlip` from the form (validated on construction)."""
        is_individual = self.type_combo.currentData() == RECIPIENT_INDIVIDUAL
        zero = Decimal("0")
        return T4ASlip(
            tax_year=self._tax_year,
            recipient_type=self.type_combo.currentData(),
            recipient_last_name=self._text_or_none(self.last_name) if is_individual else None,
            recipient_first_name=self._text_or_none(self.first_name) if is_individual else None,
            recipient_initial=self._text_or_none(self.initial) if is_individual else None,
            recipient_business_name=None
            if is_individual
            else self._text_or_none(self.business_name),
            recipient_sin=self._text_or_none(self.sin) if is_individual else None,
            recipient_bn=None if is_individual else self._text_or_none(self.bn),
            recipient_account_number=self._text_or_none(self.account_number),
            address_line1=self._text_or_none(self.address_line1),
            address_line2=self._text_or_none(self.address_line2),
            city=self._text_or_none(self.city),
            province=self._text_or_none(self.province),
            postal_code=self._text_or_none(self.postal_code),
            country=self._text_or_none(self.country),
            box_016_pension=self.box_016.value_or(zero),
            box_018_lump_sum=self.box_018.value_or(zero),
            box_020_self_employed_commissions=self.box_020.value_or(zero),
            box_022_income_tax=self.box_022.value_or(zero),
            box_024_annuities=self.box_024.value_or(zero),
            box_048_fees_for_services=self.box_048.value_or(zero),
        )
