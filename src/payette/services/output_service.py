# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Assemble and generate a run's payment output: paystubs and cheques.

The seam between the database and the pure PDF renderers in
:mod:`payette.output`. Given a finalized native pay run, this service reads the
employer, employees, pay lines, and year-to-date figures, builds the validated
:class:`~payette.output.paystub.PaystubData` /
:class:`~payette.output.cheque.ChequeRegisterData` value objects, and drives the
renderers. It also owns the **cheque-number sequence**: the register draws
sequential numbers from ``app_settings.next_cheque_number`` and, once the files
are written, advances the stored counter — the app only writes files the
operator submits; it never moves money.

Only **native** runs produce output (imported entries are transcribed,
with no paystub/payment). Generation is CPU/IO-bound but not database-heavy;
callers run it on a worker thread so the GUI stays
responsive. No SIN or banking detail is ever placed on a paystub.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from payette.formatting import address_lines, employee_address_lines
from payette.logging import get_logger
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine, PayRun
from payette.output.cheque import (
    ChequeEntry,
    ChequeLayout,
    ChequeRegisterData,
    render_cheque_register,
    render_cheques,
)
from payette.output.eft import EftEntry, EftFileData, get_generator
from payette.output.paystub import PayFigures, PaystubData, render_paystub_set

# Year-end output re-exports (service-layer seam for the year-end view). These
# give the UI a single service seam for the T4 Other-Information type/constants —
# and, via the lazy wrapper below, the Quebec RL-1 XML — so no UI module imports
# ``payette.output.*`` directly. ``payette.output.t4`` / ``payette.output.t4_xml``
# do not import the service layer, so re-exporting them here is cycle-safe; the
# ``X as X`` form marks them as explicit re-exports (mypy strict / ruff). The RL-1
# generator is wrapped lazily below instead, because ``payette.output.rl1`` imports
# ``payette.services.yearend`` and a top-level import would form an import cycle.
from payette.output.t4 import T4SlipData as T4SlipData
from payette.output.t4_xml import (
    MAX_OTHER_INFORMATION_PER_SLIP as MAX_OTHER_INFORMATION_PER_SLIP,
)
from payette.output.t4_xml import (
    OTHER_INFORMATION_LABELS as OTHER_INFORMATION_LABELS,
)
from payette.services.cheque_assignment_service import (
    get_cheque_assignment,
    record_cheque_assignment,
)
from payette.services.eft_assignment_service import (
    get_eft_assignment,
    record_eft_assignment,
)
from payette.services.employee_service import get_employee
from payette.services.employer_service import get_employer, save_employer
from payette.services.payruns import get_lines, get_run, ytd_line_totals
from payette.services.settings_service import load_app_settings, save_app_settings

_logger = get_logger("payette.services.output")


class OutputServiceError(Exception):
    """Base class for payment-output generation errors."""


class NoEmployerProfileError(OutputServiceError):
    """Raised when output is requested before the employer profile is saved.

    A compliant paystub and a cheque both need the employer's identity; there is
    nothing to put on them until the employer profile exists.
    """


class NotNativeRunError(OutputServiceError):
    """Raised when payment output is requested for a non-native run.

    Imported entries are transcribed historical figures and deliberately produce
    no paystub, cheque, or EFT output.
    """


class NoOutputLinesError(OutputServiceError):
    """Raised when a run has no lines eligible for the requested output."""


class RunNotFinalizedError(OutputServiceError):
    """Raised when payment output is requested for a draft (unfinalized) run.

    Paystub/cheque/EFT output pins a year-to-date figure that is built from
    **finalized** lines only; generating for a still-draft run would exclude the
    run's own not-yet-finalized line from its inclusive YTD, producing an
    internally inconsistent statement. Output is therefore gated on finalization.
    """


class MissingEftConfigError(OutputServiceError):
    """Raised when the employer's EFT originator configuration is incomplete.

    A Standard-005 file needs the employer's originator ID, settlement account,
    and originator names; there is nothing to build the header/return path from
    until they are saved. The message names the missing fields, never any
    banking value.
    """


class MissingEmployeeBankingError(OutputServiceError):
    """Raised when an EFT-method employee lacks valid banking details.

    The message identifies the employee by number, never by banking value
    — the underlying validation error, which could echo the account
    number, is deliberately not chained.
    """


def _employer_display(employer: Employer) -> tuple[str, list[str]]:
    """Return the employer's display name and address lines for output."""
    name = employer.operating_name or employer.legal_name
    address = address_lines(
        line1=employer.address_line1,
        line2=employer.address_line2,
        city=employer.city,
        province=employer.province,
        postal_code=employer.postal_code,
        country=employer.country,
    )
    return name, address


def _ordered_lines_with_employees(
    lines: list[PayLine], db_path: Path | str | None
) -> list[tuple[PayLine, Employee]]:
    """Pair each line with its employee, ordered by employee number.

    Raises:
        OutputServiceError: If a line references an employee that cannot be read
            (an internal invariant — a line always has a valid employee).
    """
    paired: list[tuple[PayLine, Employee]] = []
    for line in lines:
        employee = get_employee(line.employee_id, db_path=db_path)
        if employee is None:  # pragma: no cover - a line always has an employee
            raise OutputServiceError(f"Pay line references unknown employee {line.employee_id}")
        paired.append((line, employee))
    paired.sort(key=lambda pair: pair[1].employee_number)
    return paired


def _require_native_run(pay_run_id: int, db_path: Path | str | None) -> tuple[PayRun, Employer]:
    """Load and validate the run and employer for output generation."""
    run = get_run(pay_run_id, db_path=db_path)
    if run is None:
        raise OutputServiceError(f"No pay run with id {pay_run_id}")
    if run.origin != "native":
        raise NotNativeRunError(
            f"Pay run {pay_run_id} is imported; imported entries produce no payment output"
        )
    if run.status != "finalized":
        raise RunNotFinalizedError(
            f"Pay run {pay_run_id} is a draft; finalize it before generating payment output"
        )
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError(
            "Save the employer profile before generating paystubs or cheques"
        )
    return run, employer


def assemble_paystubs(
    pay_run_id: int,
    *,
    show_ytd: bool | None = None,
    db_path: Path | str | None = None,
) -> list[PaystubData]:
    """Build the per-employee :class:`PaystubData` for a run.

    Args:
        pay_run_id: The native run to build paystubs for.
        show_ytd: Whether to include YTD columns; ``None`` (default) reads the
            operator's ``app_settings.paystub_show_ytd`` preference.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        One :class:`PaystubData` per line, ordered by employee number.

    Raises:
        NoOutputLinesError: If the run has no lines.
        NotNativeRunError / NoEmployerProfileError: See :func:`_require_native_run`.
    """
    run, employer = _require_native_run(pay_run_id, db_path)
    lines = get_lines(pay_run_id, db_path=db_path)
    if not lines:
        raise NoOutputLinesError(f"Pay run {pay_run_id} has no lines to render")

    include_ytd = (
        load_app_settings(db_path=db_path).paystub_show_ytd if show_ytd is None else show_ytd
    )
    employer_name, employer_address = _employer_display(employer)
    tax_year = run.pay_date.year

    paystubs: list[PaystubData] = []
    for line, employee in _ordered_lines_with_employees(lines, db_path):
        ytd_figures: PayFigures | None = None
        if include_ytd:
            ytd = ytd_line_totals(line.employee_id, tax_year, run.pay_date, db_path=db_path)
            ytd_figures = PayFigures(
                gross=ytd.gross,
                bonus=ytd.bonus,
                federal_tax=ytd.federal_tax,
                provincial_tax=ytd.provincial_tax,
                cpp=ytd.cpp,
                cpp2=ytd.cpp2,
                ei=ytd.ei,
                rpp=ytd.rpp,
                union_dues=ytd.union_dues,
                other_deductions=ytd.other_deductions,
                net=ytd.net,
            )
        paystubs.append(
            PaystubData(
                employer_name=employer_name,
                employer_address_lines=employer_address,
                employee_name=employee.full_name,
                employee_number=employee.employee_number,
                employee_address_lines=employee_address_lines(employee),
                province_of_employment=line.province_of_employment,
                pay_date=run.pay_date,
                period_start=run.period_start,
                period_end=run.period_end,
                pay_period=run.pay_period,
                current=PayFigures.from_line(line),
                ytd=ytd_figures,
            )
        )
    return paystubs


def generate_paystubs(
    pay_run_id: int,
    out_path: Path | str,
    *,
    show_ytd: bool | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a run's paystub set to one PDF.

    Runs on a worker thread. Returns the written path.

    Args:
        pay_run_id: The native run.
        out_path: Destination PDF path.
        show_ytd: Override the YTD-column preference; ``None`` uses settings.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.
    """
    paystubs = assemble_paystubs(pay_run_id, show_ytd=show_ytd, db_path=db_path)
    path = render_paystub_set(paystubs, out_path)
    _logger.info("paystubs_generated", pay_run_id=pay_run_id, count=len(paystubs))
    return path


class ChequeGenerationResult(BaseModel):
    """The outcome of generating a run's cheque register (and optional cheques).

    Frozen. Reports the written file paths and the span of cheque numbers
    consumed, so the UI can confirm what was produced and which numbers advanced.

    Attributes:
        register_path: The written cheque-register PDF.
        cheques_path: The written printable-cheques PDF, or ``None`` if not asked.
        count: The number of cheques written.
        first_cheque_number: The first cheque number assigned.
        last_cheque_number: The last cheque number assigned.
        total: The sum of all cheque amounts.
    """

    model_config = ConfigDict(frozen=True)

    register_path: Path
    cheques_path: Path | None
    count: int
    first_cheque_number: int
    last_cheque_number: int
    total: Decimal


def assemble_cheque_register(
    pay_run_id: int,
    *,
    start_number: int,
    db_path: Path | str | None = None,
) -> ChequeRegisterData:
    """Build the :class:`ChequeRegisterData` for a run's cheque-method employees.

    Includes only employees paid by cheque (``payment_method == "cheque"``) whose
    net pay for the run is positive — a cheque cannot be written for a zero or
    negative amount (e.g. a reversal line is skipped). Cheque numbers are assigned
    sequentially from ``start_number`` in employee-number order.

    Args:
        pay_run_id: The native run.
        start_number: The first cheque number to assign.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled :class:`ChequeRegisterData`.

    Raises:
        NoOutputLinesError: If no cheque-method employee has a positive net.
    """
    run, employer = _require_native_run(pay_run_id, db_path)
    lines = get_lines(pay_run_id, db_path=db_path)
    employer_name, _ = _employer_display(employer)

    entries: list[ChequeEntry] = []
    number = start_number
    for line, employee in _ordered_lines_with_employees(lines, db_path):
        if employee.payment_method != "cheque" or line.net <= 0:
            continue
        entries.append(
            ChequeEntry(
                cheque_number=number,
                payee=employee.full_name,
                amount=line.net,
                employee_number=employee.employee_number,
            )
        )
        number += 1

    if not entries:
        raise NoOutputLinesError(
            f"Pay run {pay_run_id} has no cheque-method employees with a positive net pay"
        )
    return ChequeRegisterData(employer_name=employer_name, pay_date=run.pay_date, entries=entries)


def generate_cheque_register(
    pay_run_id: int,
    register_path: Path | str,
    *,
    include_cheques: bool = False,
    cheques_path: Path | str | None = None,
    layout: ChequeLayout | None = None,
    db_path: Path | str | None = None,
) -> ChequeGenerationResult:
    """Assemble, render, and record a run's cheque register.

    Draws sequential cheque numbers from ``app_settings.next_cheque_number``,
    renders the register (and, when asked, a printable cheque per employee), and
    then advances the stored counter by the number of cheques written. The
    counter is advanced **after** the files are written, so a render failure does
    not consume numbers (single-operator desktop — there is no concurrent writer).

    Args:
        pay_run_id: The native run.
        register_path: Destination path for the register PDF.
        include_cheques: When ``True``, also render printable cheques.
        cheques_path: Destination for the cheques PDF (required when
            ``include_cheques`` is set).
        layout: Optional cheque-field layout override.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`ChequeGenerationResult` describing what was written.

    Raises:
        ValueError: If ``include_cheques`` is set without ``cheques_path``.
        NoOutputLinesError: If no cheque is due for the run.
    """
    if include_cheques and cheques_path is None:
        raise ValueError("cheques_path is required when include_cheques is set")

    settings = load_app_settings(db_path=db_path)
    # Reuse this run's previously-assigned cheque numbers on a regeneration so a
    # re-print doesn't burn fresh numbers or race the counter;
    # a first generation draws from the running sequence.
    existing = get_cheque_assignment(pay_run_id, db_path=db_path)
    start_number = (
        existing.first_cheque_number if existing is not None else settings.next_cheque_number
    )
    data = assemble_cheque_register(pay_run_id, start_number=start_number, db_path=db_path)

    register = render_cheque_register(data, register_path)
    written_cheques: Path | None = None
    if include_cheques and cheques_path is not None:
        written_cheques = render_cheques(data, cheques_path, layout=layout)

    count = len(data.entries)
    last_number = start_number + count - 1
    # Record the assignment (after the files exist), and advance the running
    # sequence only on the FIRST generation — a regeneration reuses the recorded
    # numbers and leaves the counter untouched.
    record_cheque_assignment(pay_run_id, start_number, count, db_path=db_path)
    if existing is None:
        save_app_settings(
            settings.model_copy(update={"next_cheque_number": start_number + count}),
            db_path=db_path,
        )
    _logger.info(
        "cheque_register_generated",
        pay_run_id=pay_run_id,
        count=count,
        first_cheque_number=start_number,
        last_cheque_number=last_number,
    )
    return ChequeGenerationResult(
        register_path=register,
        cheques_path=written_cheques,
        count=count,
        first_cheque_number=start_number,
        last_cheque_number=last_number,
        total=data.total,
    )


# EFT originator fields the employer must supply before an EFT file can be built,
# mapped to the human name used in a "missing" message (never a banking value).
_REQUIRED_EFT_CONFIG: tuple[tuple[str, str], ...] = (
    ("eft_originator_id", "originator ID"),
    ("eft_settlement_institution", "settlement institution"),
    ("eft_settlement_transit", "settlement transit"),
    ("eft_settlement_account", "settlement account"),
    ("eft_originator_short_name", "originator short name"),
    ("eft_originator_long_name", "originator long name"),
)


def _n_digits(value: str, n: int) -> bool:
    """Return whether ``value`` is exactly ``n`` decimal digits."""
    return len(value) == n and value.isdigit()


# Shape edits for the employer originator/settlement fields. The generic
# CPA-005 routing is ``0`` + institution(3) + transit(5): a short or non-numeric
# settlement institution/transit would otherwise silently zero-fill into a
# *wrong* return-path routing, and an over-length originator ID/name would be
# silently truncated to a value that mismatches what the bank has on file — both
# file-reject or misroute risks on a real payment file. Each rule is (field,
# label, predicate); the label names the field and format, never a banking value.
_EFT_SHAPE_EDITS: tuple[tuple[str, str, Callable[[str], bool]], ...] = (
    ("eft_settlement_institution", "settlement institution (3 digits)", lambda v: _n_digits(v, 3)),
    ("eft_settlement_transit", "settlement transit (5 digits)", lambda v: _n_digits(v, 5)),
    ("eft_settlement_account", "settlement account (1-12 characters)", lambda v: 1 <= len(v) <= 12),
    ("eft_originator_id", "originator ID (1-10 characters)", lambda v: 1 <= len(v) <= 10),
    (
        "eft_originator_short_name",
        "originator short name (max 15 characters)",
        lambda v: len(v) <= 15,
    ),
    (
        "eft_originator_long_name",
        "originator long name (max 30 characters)",
        lambda v: len(v) <= 30,
    ),
)


class EftGenerationResult(BaseModel):
    """The outcome of generating a run's EFT credit file.

    Frozen. Reports the written file, the number and total of the credits, and
    the file-creation number consumed (which is then rotated on the employer).

    Attributes:
        path: The written EFT file.
        count: The number of direct-deposit credits written.
        total: The sum of all credit amounts.
        file_creation_number: The file-creation number stamped on this file.
        format_key: The payment-file format used (e.g. ``cpa005``).
    """

    model_config = ConfigDict(frozen=True)

    path: Path
    count: int
    total: Decimal
    file_creation_number: int
    format_key: str


def _require_eft_config(employer: Employer) -> None:
    """Raise :class:`MissingEftConfigError` if EFT originator fields are unset."""
    missing = [
        label
        for field, label in _REQUIRED_EFT_CONFIG
        if not (getattr(employer, field) or "").strip()
    ]
    if missing:
        raise MissingEftConfigError(
            "Employer EFT configuration is incomplete; missing: " + ", ".join(missing)
        )
    # Shape edits: reject a malformed settlement routing or an
    # over-length originator ID/name loudly here rather than silently
    # serializing a wrong/truncated value into the file. Value-free.
    invalid = [
        label
        for field, label, is_valid in _EFT_SHAPE_EDITS
        if not is_valid((getattr(employer, field) or "").strip())
    ]
    if invalid:
        raise MissingEftConfigError(
            "Employer EFT configuration is invalid; check the format of: " + ", ".join(invalid)
        )


def assemble_eft(
    pay_run_id: int,
    *,
    creation_date: date,
    creation_number: int | None = None,
    db_path: Path | str | None = None,
) -> EftFileData:
    """Build the :class:`EftFileData` for a run's EFT-method employees.

    Includes only employees paid by EFT (``payment_method == "eft"``) whose net
    pay for the run is positive — there is no deposit to make for a zero or
    negative amount. Entries are ordered by employee number. The employer's
    originator identity and settlement account seed the header and the default
    return path.

    Args:
        pay_run_id: The native run.
        creation_date: The file-creation date to stamp in the header (the due
            date is the run's pay date).
        creation_number: File-creation number to stamp; ``None`` uses the
            employer's current rotating ``eft_file_creation_number``. A
            regeneration passes the number recorded for the run so the re-render
            reproduces the original file.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled :class:`EftFileData`.

    Raises:
        MissingEftConfigError: If the employer's EFT configuration is incomplete.
        MissingEmployeeBankingError: If an EFT employee lacks valid banking details.
        NoOutputLinesError: If no EFT-method employee has a positive net.
        NotNativeRunError / NoEmployerProfileError: See :func:`_require_native_run`.
    """
    run, employer = _require_native_run(pay_run_id, db_path)
    _require_eft_config(employer)
    lines = get_lines(pay_run_id, db_path=db_path)

    entries: list[EftEntry] = []
    for line, employee in _ordered_lines_with_employees(lines, db_path):
        if employee.payment_method != "eft" or line.net <= 0:
            continue
        try:
            # Construct with the validated banking shape. A failure here could
            # carry the account value in the pydantic error, so it is caught and
            # replaced with an employee-scoped message and never chained.
            entries.append(
                EftEntry(
                    payee_name=employee.full_name,
                    amount=line.net,
                    institution=employee.bank_institution or "",
                    transit=employee.bank_transit or "",
                    account=employee.bank_account or "",
                    reference=employee.employee_number,
                )
            )
        except ValidationError:
            raise MissingEmployeeBankingError(
                f"Employee {employee.employee_number} has missing or invalid "
                "banking details required for an EFT deposit"
            ) from None

    if not entries:
        raise NoOutputLinesError(
            f"Pay run {pay_run_id} has no EFT-method employees with a positive net pay"
        )

    # mypy: the required fields are non-None after _require_eft_config.
    return EftFileData(
        originator_id=employer.eft_originator_id or "",
        originator_short_name=employer.eft_originator_short_name or "",
        originator_long_name=employer.eft_originator_long_name or "",
        file_creation_number=(
            creation_number if creation_number is not None else employer.eft_file_creation_number
        ),
        creation_date=creation_date,
        due_date=run.pay_date,
        settlement_institution=employer.eft_settlement_institution or "",
        settlement_transit=employer.eft_settlement_transit or "",
        settlement_account=employer.eft_settlement_account or "",
        entries=entries,
    )


def generate_eft(
    pay_run_id: int,
    out_path: Path | str,
    *,
    format_key: str | None = None,
    creation_date: date | None = None,
    db_path: Path | str | None = None,
) -> EftGenerationResult:
    """Assemble, write, and record a run's EFT credit file.

    Assembles the EFT-method credits, writes the file with the selected
    payment-file generator (``format_key`` or ``app_settings.default_bank_format``),
    then advances the employer's rotating file-creation number (0001-9999,
    wrapping after 9999). The counter is advanced **after** the file is written,
    so a failure does not consume a number (single-operator desktop — no
    concurrent writer). The app only writes the file; it never moves money.

    On a **regeneration** (the run's file was generated before), the previously
    assigned creation number is reused and the rotating counter is left untouched
    so a re-render reproduces the file already submitted rather than burning a
    fresh number.

    Args:
        pay_run_id: The native run.
        out_path: Destination path for the EFT file.
        format_key: Payment-file format to use; ``None`` reads the operator's
            ``app_settings.default_bank_format``.
        creation_date: File-creation date; ``None`` uses today's date.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`EftGenerationResult` describing what was written.

    Raises:
        KeyError: If ``format_key`` names no registered generator.
        MissingEftConfigError / MissingEmployeeBankingError / NoOutputLinesError:
            See :func:`assemble_eft`.
    """
    settings = load_app_settings(db_path=db_path)
    chosen_format = format_key or settings.default_bank_format
    generator = get_generator(chosen_format)

    # Reuse this run's previously-assigned creation number on a regeneration so a
    # re-render doesn't burn a fresh number or race the rotating counter;
    # a first generation stamps the employer's current one.
    existing = get_eft_assignment(pay_run_id, db_path=db_path)
    reused = existing.file_creation_number if existing is not None else None

    stamp = creation_date or date.today()
    data = assemble_eft(pay_run_id, creation_date=stamp, creation_number=reused, db_path=db_path)
    path = generator.generate(data, out_path)

    # Record the assignment (after the file exists), and advance the employer's
    # rotating counter only on the FIRST generation — a regeneration reuses the
    # recorded number and leaves the counter untouched.
    record_eft_assignment(pay_run_id, data.file_creation_number, chosen_format, db_path=db_path)
    if existing is None:
        employer = get_employer(db_path=db_path)
        if employer is not None:  # always present — assemble_eft required it
            current = employer.eft_file_creation_number
            next_number = current + 1 if current < 9999 else 1
            save_employer(
                employer.model_copy(update={"eft_file_creation_number": next_number}),
                db_path=db_path,
            )

    _logger.info(
        "eft_file_generated",
        pay_run_id=pay_run_id,
        count=len(data.entries),
        file_creation_number=data.file_creation_number,
        format_key=chosen_format,
    )
    return EftGenerationResult(
        path=path,
        count=len(data.entries),
        total=data.total,
        file_creation_number=data.file_creation_number,
        format_key=chosen_format,
    )


def generate_rl1_xml(
    tax_year: int,
    out_path: Path | str,
    *,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and write a year's Quebec RL-1 slips + Sommaire XML.

    A thin service-layer pass-through to
    :func:`payette.output.rl1.generate_rl1_xml`, so the year-end view routes RL-1
    generation through the service layer like the T4 artifacts rather than
    importing :mod:`payette.output` directly. Runs on a worker thread; the
    operator uploads the file to Revenu Québec themselves —
    the app never submits.

    The underlying import is deferred to call time because
    :mod:`payette.output.rl1` imports :mod:`payette.services.yearend`; a top-level
    import here would form an import cycle during package initialization.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.xml`` path.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written XML path.
    """
    from payette.output.rl1 import generate_rl1_xml as _output_generate_rl1_xml

    return _output_generate_rl1_xml(tax_year, out_path, db_path=db_path)


def generate_rl1_pdf(
    tax_year: int,
    out_path: Path | str,
    *,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a year's Quebec RL-1 slips + Sommaire PDF.

    The human/employee copy of the RL-1 — a facsimile of the Revenu Québec RL-1
    slip and RLZ-1.S Sommaire. A thin service-layer pass-through to
    :func:`payette.output.rl1.generate_rl1_pdf` (deferred import, as with the XML
    path, to avoid the ``output.rl1`` → ``services.yearend`` import cycle). Runs
    on a worker thread; the operator hands the PDF to the employee while the XML
    is the machine filing.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.pdf`` path.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.
    """
    from payette.output.rl1 import generate_rl1_pdf as _output_generate_rl1_pdf

    return _output_generate_rl1_pdf(tax_year, out_path, db_path=db_path)


def generate_rl1_summary_pdf(
    tax_year: int,
    out_path: Path | str,
    *,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and render a year's Quebec RL-1 Sommaire (RLZ-1.S) PDF.

    The Quebec parallel to the T4 Summary — a filled RLZ-1.S (or its facsimile):
    employer identity, the online-slip count, and the line-17 annual totals. A thin
    service-layer pass-through to
    :func:`payette.output.rl1.generate_rl1_summary_pdf` (deferred import, as with
    the RL-1 slip PDF/XML paths, to avoid the ``output.rl1`` →
    ``services.yearend`` import cycle). Runs on a worker thread; the operator
    files the summary with Revenu Québec themselves — the app never submits.

    Args:
        tax_year: The calendar tax year.
        out_path: Destination ``.pdf`` path.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The written PDF path.
    """
    from payette.output.rl1 import generate_rl1_summary_pdf as _output_generate_rl1_summary_pdf

    return _output_generate_rl1_summary_pdf(tax_year, out_path, db_path=db_path)
