# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Read-only reporting service — the ledger-view seam for the app's reports.

This module assembles the report catalogue from data that already exists in the
store. It is **read-only** in the figures it reports: every figure traces to a
stored ``pay_line`` / ``pay_run`` / ``remittance`` / ``t4_slip`` / ``employee``
value. It performs **no recomputation and no re-rounding** — it reads the
CRA-rounded figures written by the pay-run, remittance, and year-end paths, sums
them in :class:`~decimal.Decimal` in Python (**never** via SQL ``SUM``, which
would cast the canonical-decimal TEXT money columns to float), and hands frozen
value objects to the UI.

**Strictly read-only — no report writes.** :func:`t4_reconciliation` compares the
year's ledger totals against the *stored* ``t4_slip`` rows; when none exist yet it
returns an empty report flagged ``slips_present=False`` so the UI can prompt the
operator to run Year-End first, rather than materialising slips as a side effect of
opening a report. Slip generation stays where it belongs — the
year-end path (:func:`~payette.services.yearend.refresh_t4_slips`).

Reports covered (scope IDs in parentheses):

* Employee roster (A1) — :func:`employee_roster`.
* Payroll register, per run (B1) — :func:`payroll_register`.
* Payroll journal, double-entry postings (C1) — :func:`payroll_journal`.
* General ledger, postings grouped by account (C2) — :func:`general_ledger`.
* Employer cost of labour (D1) — :func:`cost_of_labour`.
* Remittance / PD7A recap (E1) — :func:`remittance_recap`.
* T4 reconciliation (E2) — :func:`t4_reconciliation`.
* Per-employee detail (A2) — :func:`employee_detail`.
* Payroll summary over a range (B2) — :func:`payroll_summary`.

Native vs imported is always distinguished (``origin``): imported runs carry
transcribed historical figures and were booked elsewhere, so aggregate reports
separate or flag them and default to native-only where the scope calls for it.
Employer-side postings/columns are only populated on native lines.

Account identity is handled with **default ``Parent:Child``
category labels only** (the ``ACCT_*`` constants below); no per-accountant
account-code mapping is stored.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from payette.db import connect, fetch_all
from payette.engine.interface import AnnualMaximums
from payette.formatting import decimal_from_text
from payette.models.employee import Employee
from payette.models.payrun import PayLine, PayRun
from payette.models.t4 import T4Slip
from payette.services.employee_service import get_employee, list_employees
from payette.services.payruns import (
    _PAY_LINE_COLUMNS,
    RunTotals,
    YtdLineTotals,
    get_lines,
    get_run,
    list_runs,
    totals_from_lines,
    ytd_line_totals,
)
from payette.services.remittances import (
    RemittanceSummary,
    RemitterFrequency,
    compute_remittances,
)
from payette.services.yearend import list_t4_slips, resolve_maximums

# --------------------------------------------------------------------------- #
# Default chart-of-accounts labels (default labels only).
#
# ``Parent:Child`` category labels matching the QuickBooks convention the app
# replaces. They are display/import labels only; the operator maps them to their
# accountant's real account codes outside the app (no mapping table). Employee
# and employer shares of CPP/CPP2/EI credit the *same*
# payable account, so each payable's balance equals the full amount owed to the
# CRA — which is what reconciles with the remittance recap (E1).
# --------------------------------------------------------------------------- #
ACCT_WAGES = "Payroll Expenses:Wages"
ACCT_FEDERAL_TAX = "Payroll Liabilities:Federal Income Tax"
ACCT_PROVINCIAL_TAX = "Payroll Liabilities:Provincial Income Tax"
ACCT_CPP = "Payroll Liabilities:CPP Payable"
ACCT_CPP2 = "Payroll Liabilities:CPP2 Payable"
ACCT_EI = "Payroll Liabilities:EI Payable"
ACCT_RPP = "Payroll Liabilities:RPP Payable"
ACCT_UNION = "Payroll Liabilities:Union Dues Payable"
ACCT_OTHER = "Payroll Liabilities:Other Deductions Payable"
ACCT_NET = "Payroll Clearing:Net Pay"
ACCT_EMPLOYER_CPP = "Payroll Expenses:Employer CPP"
ACCT_EMPLOYER_CPP2 = "Payroll Expenses:Employer CPP2"
ACCT_EMPLOYER_EI = "Payroll Expenses:Employer EI"

# The payable accounts whose balances make up the CRA source-deduction
# remittance (income tax + CPP + CPP2 + EI, employee **and** employer share).
# Σ credits on these accounts, native, in a period == the E1 remittance recap
# total for that period (the reconciliation guarantee).
CRA_REMITTANCE_ACCOUNTS: frozenset[str] = frozenset(
    {ACCT_FEDERAL_TAX, ACCT_PROVINCIAL_TAX, ACCT_CPP, ACCT_CPP2, ACCT_EI}
)

# Employee-address / roster status filter values.
ROSTER_FILTERS: tuple[str, ...] = ("all", "active", "terminated")

_ZERO = Decimal("0")


def _year_bounds(tax_year: int) -> tuple[str, str]:
    """Return the ISO ``[start, end]`` date strings bounding a tax year."""
    return f"{tax_year:04d}-01-01", f"{tax_year:04d}-12-31"


# =========================================================================== #
# A1 — Employee roster
# =========================================================================== #
class RosterRow(BaseModel):
    """One employee's row in the roster report (A1). No SIN/DOB/banking.

    Attributes:
        employee_number: Operator-assigned employee number.
        name: Full name (given + surname).
        status: ``"active"`` or ``"terminated"``.
        hire_date: Hire date, or ``None`` if unrecorded.
        termination_date: Termination date, or ``None`` if still employed.
        province_of_employment: Province/territory of employment code.
        pay_type: ``"salary"`` or ``"hourly"``.
        pay_rate: Salary-per-period or hourly rate, as stored (``Decimal``).
        pay_period: Pay-period frequency (periods/year).
        payment_method: ``"eft"`` or ``"cheque"``.
    """

    model_config = ConfigDict(frozen=True)

    employee_number: str
    name: str
    status: str
    hire_date: date | None
    termination_date: date | None
    province_of_employment: str
    pay_type: str
    pay_rate: Decimal
    pay_period: int
    payment_method: str

    @classmethod
    def from_employee(cls, employee: Employee) -> RosterRow:
        """Build a roster row from a full :class:`Employee` (drops all PII)."""
        return cls(
            employee_number=employee.employee_number,
            name=employee.full_name,
            status=employee.status,
            hire_date=employee.hire_date,
            termination_date=employee.termination_date,
            province_of_employment=employee.province_of_employment,
            pay_type=employee.pay_type,
            pay_rate=employee.pay_rate,
            pay_period=employee.pay_period,
            payment_method=employee.payment_method,
        )


def employee_roster(
    *, status_filter: str = "all", db_path: Path | str | None = None
) -> list[RosterRow]:
    """Return the employee roster (A1), optionally filtered by status.

    Args:
        status_filter: One of :data:`ROSTER_FILTERS` — ``"all"`` (default),
            ``"active"``, or ``"terminated"``.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        Roster rows ordered by employee number (SIN/DOB/banking excluded).

    Raises:
        ValueError: If ``status_filter`` is not a recognised value.
    """
    if status_filter not in ROSTER_FILTERS:
        raise ValueError(f"status_filter must be one of {', '.join(ROSTER_FILTERS)}")
    employees = list_employees(db_path=db_path)
    rows = [
        RosterRow.from_employee(emp)
        for emp in employees
        if status_filter == "all" or emp.status == status_filter
    ]
    return rows


# =========================================================================== #
# B1 — Payroll register (per run)
# =========================================================================== #
class RegisterRow(BaseModel):
    """One employee's line in a payroll register (B1).

    Attributes:
        employee_number: Operator-assigned employee number, or ``""`` if the
            employee record is missing.
        name: Full name, or a ``"#<id>"`` placeholder if the record is missing.
        origin: ``"native"`` or ``"imported"`` (the line's origin).
        gross, bonus, federal_tax, provincial_tax, cpp, cpp2, ei, rpp,
        union_dues, other_deductions, net: The stored line figures.
        employer_cpp, employer_cpp2, employer_ei: Employer-side figures (native
            lines only; zero for imported).
    """

    model_config = ConfigDict(frozen=True)

    employee_number: str
    name: str
    origin: str
    gross: Decimal
    bonus: Decimal
    federal_tax: Decimal
    provincial_tax: Decimal
    cpp: Decimal
    cpp2: Decimal
    ei: Decimal
    rpp: Decimal
    union_dues: Decimal
    other_deductions: Decimal
    net: Decimal
    employer_cpp: Decimal
    employer_cpp2: Decimal
    employer_ei: Decimal


class RegisterReport(BaseModel):
    """A payroll register for one run (B1): rows plus the run totals.

    Attributes:
        run: The :class:`PayRun` this register covers.
        rows: One :class:`RegisterRow` per line, in line order.
        totals: The aggregate :class:`RunTotals` (employee- and employer-side).
    """

    model_config = ConfigDict(frozen=True)

    run: PayRun
    rows: list[RegisterRow]
    totals: RunTotals


def payroll_register(pay_run_id: int, *, db_path: Path | str | None = None) -> RegisterReport:
    """Assemble the per-run payroll register (B1).

    Args:
        pay_run_id: The run to report.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`RegisterReport` for the run.

    Raises:
        KeyError: If ``pay_run_id`` does not exist.
    """
    run = get_run(pay_run_id, db_path=db_path)
    if run is None:
        raise KeyError(f"pay run {pay_run_id} not found")
    lines = get_lines(pay_run_id, db_path=db_path)
    names = _employee_labels(db_path=db_path)
    rows = [_register_row(line, names) for line in lines]
    return RegisterReport(run=run, rows=rows, totals=totals_from_lines(lines))


def _register_row(line: PayLine, names: dict[int, tuple[str, str]]) -> RegisterRow:
    """Build a register row from a line, labelling it from the name lookup."""
    number, name = names.get(line.employee_id, ("", f"#{line.employee_id}"))
    return RegisterRow(
        employee_number=number,
        name=name,
        origin=line.origin,
        gross=line.gross,
        bonus=line.bonus,
        federal_tax=line.federal_tax,
        provincial_tax=line.provincial_tax,
        cpp=line.cpp,
        cpp2=line.cpp2,
        ei=line.ei,
        rpp=line.rpp,
        union_dues=line.union_dues,
        other_deductions=line.other_deductions,
        net=line.net,
        employer_cpp=line.employer_cpp,
        employer_cpp2=line.employer_cpp2,
        employer_ei=line.employer_ei,
    )


def _employee_labels(*, db_path: Path | str | None = None) -> dict[int, tuple[str, str]]:
    """Map employee id -> (employee_number, full_name) for report labelling."""
    return {
        emp.id: (emp.employee_number, emp.full_name)
        for emp in list_employees(db_path=db_path)
        if emp.id is not None
    }


def _employee_departments(*, db_path: Path | str | None = None) -> dict[int, str | None]:
    """Map employee id -> current department for the cost-of-labour grouping (D1)."""
    return {emp.id: emp.department for emp in list_employees(db_path=db_path) if emp.id is not None}


# =========================================================================== #
# C1 — Payroll journal (double-entry postings)  ★
# =========================================================================== #
class JournalPosting(BaseModel):
    """A single debit-or-credit posting to one account (C1).

    Exactly one of :attr:`debit` / :attr:`credit` is non-zero.

    Attributes:
        account: The default ``Parent:Child`` account label.
        debit: Debit amount (``0`` for a credit posting).
        credit: Credit amount (``0`` for a debit posting).
    """

    model_config = ConfigDict(frozen=True)

    account: str
    debit: Decimal = _ZERO
    credit: Decimal = _ZERO


class JournalEntry(BaseModel):
    """The balanced double-entry block for one pay run (C1).

    ``ΣDr == ΣCr`` holds by construction: the employee block reproduces the
    stored net-reconciliation identity (``net = gross + bonus - Σ withholdings``)
    and each employer expense/payable pair balances on its own. The scope's C1
    posting table is followed exactly (charitable donations and QPIP are not
    journal lines — they are outside the stored net identity).

    Attributes:
        pay_date: The run's pay date (posting date).
        pay_run_id: The run these postings summarise.
        origin: ``"native"`` or ``"imported"`` (imported runs are flagged so the
            operator can exclude already-booked history).
        postings: The debit/credit postings, wages first.
        total_debit: Σ of all debits (equals :attr:`total_credit`).
        total_credit: Σ of all credits (equals :attr:`total_debit`).
    """

    model_config = ConfigDict(frozen=True)

    pay_date: date
    pay_run_id: int
    origin: str
    postings: list[JournalPosting]
    total_debit: Decimal
    total_credit: Decimal

    @property
    def is_balanced(self) -> bool:
        """Whether debits equal credits (always true for stored, finalized data)."""
        return self.total_debit == self.total_credit


class JournalReport(BaseModel):
    """A chronological payroll journal over one or more runs (C1).

    Attributes:
        entries: The per-run :class:`JournalEntry` blocks, earliest pay date
            first.
        include_employer: Whether employer-side postings were included.
        grand_total_debit: Σ debits across all entries.
        grand_total_credit: Σ credits across all entries.
    """

    model_config = ConfigDict(frozen=True)

    entries: list[JournalEntry]
    include_employer: bool
    grand_total_debit: Decimal
    grand_total_credit: Decimal


def build_journal_entry(
    run: PayRun, lines: list[PayLine], *, include_employer: bool = True
) -> JournalEntry:
    """Turn a run's lines into a balanced :class:`JournalEntry` (pure; no I/O).

    Amounts are summed to the run (per the C1 table). The employee block debits
    wages (gross + bonus) and credits each withholding payable plus net pay;
    when ``include_employer`` is set, each employer expense is debited and its
    matching share credited to the *same* CRA payable account.

    Args:
        run: The pay run (supplies ``pay_date``/``origin``/``id``).
        lines: The run's pay lines.
        include_employer: Whether to emit the employer expense/payable postings.

    Returns:
        The balanced :class:`JournalEntry`.

    Raises:
        ValueError: If the postings do not balance — which can only happen for a
            line that never passed the finalize-time net reconciliation guard.
    """
    t = totals_from_lines(lines)
    # income_tax on RunTotals folds federal + provincial; re-split from the lines
    # so the journal shows the two CRA payables separately.
    federal_tax = sum((line.federal_tax for line in lines), _ZERO)
    provincial_tax = sum((line.provincial_tax for line in lines), _ZERO)

    postings: list[JournalPosting] = [
        JournalPosting(account=ACCT_WAGES, debit=t.gross + t.bonus),
        JournalPosting(account=ACCT_FEDERAL_TAX, credit=federal_tax),
        JournalPosting(account=ACCT_PROVINCIAL_TAX, credit=provincial_tax),
        JournalPosting(account=ACCT_CPP, credit=t.cpp),
        JournalPosting(account=ACCT_CPP2, credit=t.cpp2),
        JournalPosting(account=ACCT_EI, credit=t.ei),
        JournalPosting(account=ACCT_RPP, credit=t.rpp),
        JournalPosting(account=ACCT_UNION, credit=t.union_dues),
        JournalPosting(account=ACCT_OTHER, credit=t.other_deductions),
        JournalPosting(account=ACCT_NET, credit=t.net),
    ]
    if include_employer:
        postings.extend(
            [
                JournalPosting(account=ACCT_EMPLOYER_CPP, debit=t.employer_cpp),
                JournalPosting(account=ACCT_CPP, credit=t.employer_cpp),
                JournalPosting(account=ACCT_EMPLOYER_CPP2, debit=t.employer_cpp2),
                JournalPosting(account=ACCT_CPP2, credit=t.employer_cpp2),
                JournalPosting(account=ACCT_EMPLOYER_EI, debit=t.employer_ei),
                JournalPosting(account=ACCT_EI, credit=t.employer_ei),
            ]
        )

    # Drop zero-amount postings for readability, but keep at least the wages/net
    # spine so an all-zero run still renders a (balanced) block.
    postings = [p for p in postings if p.debit != _ZERO or p.credit != _ZERO]
    total_debit = sum((p.debit for p in postings), _ZERO)
    total_credit = sum((p.credit for p in postings), _ZERO)
    if total_debit != total_credit:
        raise ValueError(
            f"pay run {run.id} journal does not balance: "
            f"debit {total_debit} != credit {total_credit}"
        )
    if run.id is None:  # pragma: no cover - persisted runs always carry an id
        raise ValueError("cannot build a journal entry for an unsaved run")
    return JournalEntry(
        pay_date=run.pay_date,
        pay_run_id=run.id,
        origin=run.origin,
        postings=postings,
        total_debit=total_debit,
        total_credit=total_credit,
    )


def payroll_journal(
    *,
    tax_year: int | None = None,
    start: date | None = None,
    end: date | None = None,
    include_imported: bool = False,
    include_employer: bool = True,
    finalized_only: bool = True,
    db_path: Path | str | None = None,
) -> JournalReport:
    """Assemble the chronological payroll journal (C1).

    Args:
        tax_year: Restrict to runs paid in this tax year (convenience for
            ``start``/``end`` of the whole year). Ignored when ``start``/``end``
            are given.
        start: Inclusive earliest pay date.
        end: Inclusive latest pay date.
        include_imported: Include imported (transcribed) runs, flagged. Default
            ``False`` — imported history was booked elsewhere.
        include_employer: Emit the employer-side postings. Default ``True``.
        finalized_only: Only include finalized runs (default ``True``); draft
            runs are excluded from accountant output.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`JournalReport`, entries ordered by pay date ascending.
    """
    runs = _select_runs(
        tax_year=tax_year,
        start=start,
        end=end,
        include_imported=include_imported,
        finalized_only=finalized_only,
        db_path=db_path,
    )
    # Batch-load all lines for the selected runs in one query (avoids per-run
    # get_lines connection churn); grouping is identical to per-run reads.
    lines_by_run = _lines_by_run([run.id for run in runs if run.id is not None], db_path=db_path)
    entries: list[JournalEntry] = []
    for run in runs:
        assert run.id is not None
        lines = lines_by_run.get(run.id, [])
        entries.append(build_journal_entry(run, lines, include_employer=include_employer))
    grand_debit = sum((e.total_debit for e in entries), _ZERO)
    grand_credit = sum((e.total_credit for e in entries), _ZERO)
    return JournalReport(
        entries=entries,
        include_employer=include_employer,
        grand_total_debit=grand_debit,
        grand_total_credit=grand_credit,
    )


# =========================================================================== #
# C2 — General ledger (postings grouped by account, running balance)
# =========================================================================== #
class GLLine(BaseModel):
    """One posting within a general-ledger account group (C2).

    Attributes:
        pay_date: The posting date.
        pay_run_id: The originating run.
        origin: ``"native"`` or ``"imported"``.
        debit: Debit amount.
        credit: Credit amount.
        balance: Running ``Decimal`` balance after this posting (debit-positive).
    """

    model_config = ConfigDict(frozen=True)

    pay_date: date
    pay_run_id: int
    origin: str
    debit: Decimal
    credit: Decimal
    balance: Decimal


class GLAccountGroup(BaseModel):
    """All postings for one account, with subtotals and a closing balance (C2).

    Attributes:
        account: The account label.
        lines: Postings in date order, each carrying its running balance.
        total_debit: Σ debits for the account.
        total_credit: Σ credits for the account.
        closing_balance: Debit-positive closing balance (``total_debit -
            total_credit``).
    """

    model_config = ConfigDict(frozen=True)

    account: str
    lines: list[GLLine]
    total_debit: Decimal
    total_credit: Decimal
    closing_balance: Decimal


class GeneralLedgerReport(BaseModel):
    """The general ledger (C2): the C1 postings re-grouped by account.

    Attributes:
        groups: One :class:`GLAccountGroup` per account, in a stable account
            order.
    """

    model_config = ConfigDict(frozen=True)

    groups: list[GLAccountGroup]


# Stable presentation order for GL accounts (expenses, then CRA payables, then
# other payables, then the net-pay clearing account).
_ACCOUNT_ORDER: tuple[str, ...] = (
    ACCT_WAGES,
    ACCT_EMPLOYER_CPP,
    ACCT_EMPLOYER_CPP2,
    ACCT_EMPLOYER_EI,
    ACCT_FEDERAL_TAX,
    ACCT_PROVINCIAL_TAX,
    ACCT_CPP,
    ACCT_CPP2,
    ACCT_EI,
    ACCT_RPP,
    ACCT_UNION,
    ACCT_OTHER,
    ACCT_NET,
)


def general_ledger(
    *,
    tax_year: int | None = None,
    start: date | None = None,
    end: date | None = None,
    include_imported: bool = False,
    include_employer: bool = True,
    finalized_only: bool = True,
    db_path: Path | str | None = None,
) -> GeneralLedgerReport:
    """Assemble the general ledger (C2) from the same postings as C1.

    Re-groups the journal postings by account, orders each account's postings by
    date, and carries a debit-positive running :class:`~decimal.Decimal` balance.
    No new figures — identical arguments to :func:`payroll_journal`.
    """
    journal = payroll_journal(
        tax_year=tax_year,
        start=start,
        end=end,
        include_imported=include_imported,
        include_employer=include_employer,
        finalized_only=finalized_only,
        db_path=db_path,
    )
    # Collect postings per account, preserving chronological entry order.
    by_account: dict[str, list[tuple[date, int, str, Decimal, Decimal]]] = {}
    for entry in journal.entries:
        for posting in entry.postings:
            by_account.setdefault(posting.account, []).append(
                (entry.pay_date, entry.pay_run_id, entry.origin, posting.debit, posting.credit)
            )

    groups: list[GLAccountGroup] = []
    ordered_accounts = [a for a in _ACCOUNT_ORDER if a in by_account]
    ordered_accounts += [a for a in by_account if a not in _ACCOUNT_ORDER]
    for account in ordered_accounts:
        raw = by_account[account]
        balance = _ZERO
        total_debit = _ZERO
        total_credit = _ZERO
        lines: list[GLLine] = []
        for pay_date, run_id, origin, debit, credit in raw:
            balance += debit - credit
            total_debit += debit
            total_credit += credit
            lines.append(
                GLLine(
                    pay_date=pay_date,
                    pay_run_id=run_id,
                    origin=origin,
                    debit=debit,
                    credit=credit,
                    balance=balance,
                )
            )
        groups.append(
            GLAccountGroup(
                account=account,
                lines=lines,
                total_debit=total_debit,
                total_credit=total_credit,
                closing_balance=total_debit - total_credit,
            )
        )
    return GeneralLedgerReport(groups=groups)


# =========================================================================== #
# C3 — Trial balance (each account's closing balance as a single Dr/Cr row)
# =========================================================================== #
class TrialBalanceRow(BaseModel):
    """One account's closing balance placed in the debit or credit column (C3).

    A trial balance lists every account's closing balance in a single
    debit-or-credit column: a debit-positive closing balance (``>= 0``) sits in
    :attr:`debit`, a credit-positive balance (a negative GL closing balance) in
    :attr:`credit` as its absolute value. Exactly one column is non-zero for any
    account with a non-zero balance.

    Attributes:
        account: The account label (as ordered by :func:`general_ledger`).
        debit: The closing balance when debit-positive (``>= 0``), else ``0``.
        credit: ``abs(closing_balance)`` when credit-positive, else ``0``.
    """

    model_config = ConfigDict(frozen=True)

    account: str
    debit: Decimal
    credit: Decimal


class TrialBalanceReport(BaseModel):
    """The trial balance (C3): each account's closing balance as a Dr/Cr row.

    A trial balance must balance: :attr:`total_debit` equals
    :attr:`total_credit`. This holds **by construction** — the underlying
    general-ledger postings satisfy the double-entry identity (``ΣDr == ΣCr``),
    so summing every account's closing balance into its Dr/Cr column nets to
    zero. No figures are recomputed; the closing balances are read from
    :func:`general_ledger` and summed in :class:`~decimal.Decimal`.

    Attributes:
        rows: One :class:`TrialBalanceRow` per account, in general-ledger order.
        total_debit: Σ of the debit column.
        total_credit: Σ of the credit column (equals :attr:`total_debit`).
    """

    model_config = ConfigDict(frozen=True)

    rows: list[TrialBalanceRow]
    total_debit: Decimal
    total_credit: Decimal


def trial_balance(
    *,
    tax_year: int | None = None,
    start: date | None = None,
    end: date | None = None,
    include_imported: bool = False,
    include_employer: bool = True,
    finalized_only: bool = True,
    db_path: Path | str | None = None,
) -> TrialBalanceReport:
    """Assemble the trial balance (C3) from the general-ledger closing balances.

    Reads the same postings as :func:`general_ledger` (identical arguments) and,
    for each account group, places its debit-positive ``closing_balance`` into
    the debit column, or ``abs(closing_balance)`` into the credit column when the
    balance is credit-positive (negative). Accounts keep the general ledger's
    order. No new figures — the closing balances are read from the GL and the
    column totals are summed in :class:`~decimal.Decimal`.

    A trial balance balances by construction: because every GL posting satisfies
    ``ΣDr == ΣCr``, ``total_debit`` equals ``total_credit``.
    """
    ledger = general_ledger(
        tax_year=tax_year,
        start=start,
        end=end,
        include_imported=include_imported,
        include_employer=include_employer,
        finalized_only=finalized_only,
        db_path=db_path,
    )
    rows: list[TrialBalanceRow] = []
    total_debit = _ZERO
    total_credit = _ZERO
    for group in ledger.groups:
        balance = group.closing_balance
        if balance >= _ZERO:
            debit, credit = balance, _ZERO
        else:
            debit, credit = _ZERO, -balance
        rows.append(TrialBalanceRow(account=group.account, debit=debit, credit=credit))
        total_debit += debit
        total_credit += credit
    return TrialBalanceReport(rows=rows, total_debit=total_debit, total_credit=total_credit)


# =========================================================================== #
# B3 — Retrospective payment register
# =========================================================================== #

# Payment-method display labels (constants so the service and presentation layer
# agree on the exact text used in rows).
PAYMENT_METHOD_CHEQUE = "Cheque"
PAYMENT_METHOD_EFT = "EFT"


class PaymentRegisterRow(BaseModel):
    """One issued payment — which artifact paid whom, on which run (B3).

    Attributes:
        pay_date: The run's pay date (when the payment was issued).
        pay_run_id: The run the payment belongs to.
        method: :data:`PAYMENT_METHOD_CHEQUE` or :data:`PAYMENT_METHOD_EFT`.
        reference: The payment reference — the cheque number (e.g. ``"501"``) for
            a cheque, or the shared EFT file-creation number (e.g. ``"EFT #0042"``)
            for an EFT credit.
        employee_number: The payee's employee number.
        name: The payee's full name.
        amount: The payment amount (the line's net pay).
    """

    model_config = ConfigDict(frozen=True)

    pay_date: date
    pay_run_id: int
    method: str
    reference: str
    employee_number: str
    name: str
    amount: Decimal


class PaymentRegisterReport(BaseModel):
    """The retrospective payment register (B3): every cheque/EFT payment issued.

    Reconstructed from the persisted ``cheque_assignment`` / ``eft_assignment``
    rows joined to their finalized native runs. Per-employee
    cheque numbers are **re-derived** exactly as the cheque register assigned
    them — the run's cheque-method, positive-net lines in employee-number order,
    numbered up from the stored ``first_cheque_number``. Every EFT credit in a
    run shares that file's single creation number.

    The reconstruction reads the *current* employee payment method and number; a
    finalized run's pay lines are immutable, so the only way it can drift from
    what was printed is if an employee's payment method/number was changed after
    the file was generated. :attr:`reconstruction_exact` is ``True`` only when
    every cheque run's re-derived cheque count matched its stored count, giving
    the UI a way to flag the rare drift case rather than assert a wrong number.

    No figures are recomputed — amounts are the stored line nets, summed in
    :class:`~decimal.Decimal`.

    Attributes:
        rows: One row per issued payment, ordered by pay date, run, method, then
            employee number.
        cheque_total, eft_total, total: Σ of the amounts by method and overall.
        cheque_count, eft_count: number of payments of each method.
        reconstruction_exact: Whether every cheque run reconstructed exactly.
    """

    model_config = ConfigDict(frozen=True)

    rows: list[PaymentRegisterRow]
    cheque_total: Decimal
    eft_total: Decimal
    total: Decimal
    cheque_count: int
    eft_count: int
    reconstruction_exact: bool


def _payment_date_bounds(
    tax_year: int | None, start: date | None, end: date | None
) -> tuple[str, str]:
    """Return the ISO ``[lo, hi]`` date strings bounding the payment-register query."""
    if tax_year is not None:
        return _year_bounds(tax_year)
    lo = start.isoformat() if start is not None else "0001-01-01"
    hi = end.isoformat() if end is not None else "9999-12-31"
    return lo, hi


def _eligible_payments(
    pay_run_id: int,
    method: str,
    employees: dict[int, Employee],
    db_path: Path | str | None,
) -> list[tuple[str, str, Decimal]]:
    """Re-derive a run's payment-eligible lines for one payment method.

    Mirrors the cheque-register / EFT-file assembly order: the
    run's lines whose employee is paid by ``method`` with a positive net, ordered
    by employee number. Returns ``(employee_number, full_name, net)`` tuples.
    """
    eligible: list[tuple[str, str, Decimal]] = []
    for line in get_lines(pay_run_id, db_path=db_path):
        employee = employees.get(line.employee_id)
        if employee is None or employee.payment_method != method or line.net <= _ZERO:
            continue
        eligible.append((employee.employee_number, employee.full_name, line.net))
    eligible.sort(key=lambda item: item[0])
    return eligible


def payment_register(
    *,
    tax_year: int | None = None,
    start: date | None = None,
    end: date | None = None,
    db_path: Path | str | None = None,
) -> PaymentRegisterReport:
    """Assemble the retrospective payment register (B3) from stored assignments.

    Lists every cheque and EFT payment issued for runs whose pay date falls in
    the window (``tax_year``, or a ``start``/``end`` range; the whole history when
    all are ``None``), reconstructed from the persisted ``cheque_assignment`` /
    ``eft_assignment`` rows. See :class:`PaymentRegisterReport` for the
    reconstruction contract. Reads stored figures only; recomputes nothing.

    Args:
        tax_year: Restrict to runs paid in this tax year (takes precedence over
            ``start``/``end`` when given).
        start: Inclusive lower pay-date bound (used when ``tax_year`` is ``None``).
        end: Inclusive upper pay-date bound (used when ``tax_year`` is ``None``).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`PaymentRegisterReport`.
    """
    lo, hi = _payment_date_bounds(tax_year, start, end)
    with connect(db_path) as conn:
        cheque_rows = fetch_all(
            conn,
            """
            SELECT ca.pay_run_id, ca.first_cheque_number, ca.cheque_count, pr.pay_date
            FROM cheque_assignment ca
            JOIN pay_run pr ON pr.id = ca.pay_run_id
            WHERE pr.pay_date BETWEEN ? AND ?
            ORDER BY pr.pay_date, ca.pay_run_id
            """,
            (lo, hi),
        )
        eft_rows = fetch_all(
            conn,
            """
            SELECT ea.pay_run_id, ea.file_creation_number, pr.pay_date
            FROM eft_assignment ea
            JOIN pay_run pr ON pr.id = ea.pay_run_id
            WHERE pr.pay_date BETWEEN ? AND ?
            ORDER BY pr.pay_date, ea.pay_run_id
            """,
            (lo, hi),
        )

    employees = {emp.id: emp for emp in list_employees(db_path=db_path) if emp.id is not None}
    rows: list[PaymentRegisterRow] = []
    reconstruction_exact = True

    for row in cheque_rows:
        run_id = int(row["pay_run_id"])
        first = int(row["first_cheque_number"])
        stored_count = int(row["cheque_count"])
        pay_date = date.fromisoformat(str(row["pay_date"]))
        eligible = _eligible_payments(run_id, "cheque", employees, db_path)
        if len(eligible) != stored_count:
            reconstruction_exact = False
        for index, (number, name, net) in enumerate(eligible):
            rows.append(
                PaymentRegisterRow(
                    pay_date=pay_date,
                    pay_run_id=run_id,
                    method=PAYMENT_METHOD_CHEQUE,
                    reference=str(first + index),
                    employee_number=number,
                    name=name,
                    amount=net,
                )
            )

    for row in eft_rows:
        run_id = int(row["pay_run_id"])
        creation_number = int(row["file_creation_number"])
        pay_date = date.fromisoformat(str(row["pay_date"]))
        for number, name, net in _eligible_payments(run_id, "eft", employees, db_path):
            rows.append(
                PaymentRegisterRow(
                    pay_date=pay_date,
                    pay_run_id=run_id,
                    method=PAYMENT_METHOD_EFT,
                    reference=f"EFT #{creation_number:04d}",
                    employee_number=number,
                    name=name,
                    amount=net,
                )
            )

    rows.sort(key=lambda r: (r.pay_date, r.pay_run_id, r.method, r.employee_number))
    cheque_total = sum((r.amount for r in rows if r.method == PAYMENT_METHOD_CHEQUE), _ZERO)
    eft_total = sum((r.amount for r in rows if r.method == PAYMENT_METHOD_EFT), _ZERO)
    cheque_count = sum(1 for r in rows if r.method == PAYMENT_METHOD_CHEQUE)
    eft_count = sum(1 for r in rows if r.method == PAYMENT_METHOD_EFT)
    return PaymentRegisterReport(
        rows=rows,
        cheque_total=cheque_total,
        eft_total=eft_total,
        total=cheque_total + eft_total,
        cheque_count=cheque_count,
        eft_count=eft_count,
        reconstruction_exact=reconstruction_exact,
    )


# =========================================================================== #
# D1 — Employer cost of labour
# =========================================================================== #
class CostOfLabourRow(BaseModel):
    """One employee's employer-cost row (D1); native lines only carry employer cost.

    Attributes:
        employee_number: Operator-assigned employee number.
        name: Full name.
        department: Department / cost-centre label for the employee, or ``None``
            when unassigned or the report is not grouped
            by department. Total/subtotal rows carry the group label they total.
        earnings: Gross + bonus.
        employer_cpp, employer_cpp2, employer_ei: Employer-side contributions.
        total_cost: earnings + employer CPP + CPP2 + EI (total employer cost).
    """

    model_config = ConfigDict(frozen=True)

    employee_number: str
    name: str
    department: str | None = None
    earnings: Decimal
    employer_cpp: Decimal
    employer_cpp2: Decimal
    employer_ei: Decimal
    total_cost: Decimal


# Label for the department group holding employees with no department set. Kept a
# constant so the service and the presentation layer agree on the exact text.
NO_DEPARTMENT_LABEL = "(no department)"


class CostOfLabourDepartmentGroup(BaseModel):
    """One department's cost-of-labour rows plus its subtotal (D1, grouped).

    Attributes:
        department: The department / cost-centre label (or
            :data:`NO_DEPARTMENT_LABEL` for the unassigned bucket).
        rows: The per-employee rows in this department, employee-number order.
        subtotal: A :class:`CostOfLabourRow` summing this department's rows
            (``name`` = ``"Subtotal — <department>"``).
    """

    model_config = ConfigDict(frozen=True)

    department: str
    rows: list[CostOfLabourRow]
    subtotal: CostOfLabourRow


class CostOfLabourReport(BaseModel):
    """Employer cost of labour per employee (D1), with a totals row.

    Attributes:
        rows: One row per employee with any native activity in range.
        total: A :class:`CostOfLabourRow` grand total (``name`` = ``"Total"``).
        by_department: Whether the report is grouped by department. ``False``
            (the default) leaves :attr:`groups` empty and
            the flat per-employee :attr:`rows`/:attr:`total` unchanged.
        groups: The per-department groups (each with its own subtotal), populated
            only when :attr:`by_department` is ``True``; real departments in
            alphabetical order, the unassigned bucket last.
    """

    model_config = ConfigDict(frozen=True)

    rows: list[CostOfLabourRow]
    total: CostOfLabourRow
    by_department: bool = False
    groups: list[CostOfLabourDepartmentGroup] = Field(default_factory=list)


def cost_of_labour(
    *,
    tax_year: int | None = None,
    start: date | None = None,
    end: date | None = None,
    finalized_only: bool = True,
    by_department: bool = False,
    db_path: Path | str | None = None,
) -> CostOfLabourReport:
    """Assemble employer cost of labour per employee (D1).

    Native runs only (imported history was costed elsewhere; employer-side
    figures are populated only on native lines).

    When ``by_department`` is set, the flat per-employee
    rows are additionally grouped into :attr:`CostOfLabourReport.groups`, one per
    department with its own :class:`~decimal.Decimal` subtotal (employees with no
    department fall under :data:`NO_DEPARTMENT_LABEL`). The department is the
    employee's *current* value (Option A — the report joins the line's employee).
    The default (``by_department=False``) output is unchanged.
    """
    runs = _select_runs(
        tax_year=tax_year,
        start=start,
        end=end,
        include_imported=False,
        finalized_only=finalized_only,
        db_path=db_path,
    )
    names = _employee_labels(db_path=db_path)
    # Employee id -> current department; only needed (and looked up) when grouping.
    departments = _employee_departments(db_path=db_path) if by_department else {}
    # One query for every run's lines instead of a per-run get_lines call.
    lines_by_run = _lines_by_run([run.id for run in runs if run.id is not None], db_path=db_path)
    acc: dict[int, dict[str, Decimal]] = {}
    for run in runs:
        assert run.id is not None
        for line in lines_by_run.get(run.id, []):
            bucket = acc.setdefault(
                line.employee_id,
                {
                    "earnings": _ZERO,
                    "employer_cpp": _ZERO,
                    "employer_cpp2": _ZERO,
                    "employer_ei": _ZERO,
                },
            )
            bucket["earnings"] += line.gross + line.bonus
            bucket["employer_cpp"] += line.employer_cpp
            bucket["employer_cpp2"] += line.employer_cpp2
            bucket["employer_ei"] += line.employer_ei

    rows: list[CostOfLabourRow] = []
    for employee_id in sorted(acc, key=lambda eid: names.get(eid, ("", ""))[0]):
        b = acc[employee_id]
        number, name = names.get(employee_id, ("", f"#{employee_id}"))
        rows.append(
            CostOfLabourRow(
                employee_number=number,
                name=name,
                department=departments.get(employee_id) if by_department else None,
                earnings=b["earnings"],
                employer_cpp=b["employer_cpp"],
                employer_cpp2=b["employer_cpp2"],
                employer_ei=b["employer_ei"],
                total_cost=b["earnings"]
                + b["employer_cpp"]
                + b["employer_cpp2"]
                + b["employer_ei"],
            )
        )
    total = CostOfLabourRow(
        employee_number="",
        name="Total",
        earnings=sum((r.earnings for r in rows), _ZERO),
        employer_cpp=sum((r.employer_cpp for r in rows), _ZERO),
        employer_cpp2=sum((r.employer_cpp2 for r in rows), _ZERO),
        employer_ei=sum((r.employer_ei for r in rows), _ZERO),
        total_cost=sum((r.total_cost for r in rows), _ZERO),
    )
    if not by_department:
        return CostOfLabourReport(rows=rows, total=total)
    return CostOfLabourReport(
        rows=rows, total=total, by_department=True, groups=_group_by_department(rows)
    )


def _cost_subtotal(rows: list[CostOfLabourRow], department: str) -> CostOfLabourRow:
    """Sum a department's rows into a subtotal row (Decimal; no recomputation)."""
    return CostOfLabourRow(
        employee_number="",
        name=f"Subtotal — {department}",
        department=department,
        earnings=sum((r.earnings for r in rows), _ZERO),
        employer_cpp=sum((r.employer_cpp for r in rows), _ZERO),
        employer_cpp2=sum((r.employer_cpp2 for r in rows), _ZERO),
        employer_ei=sum((r.employer_ei for r in rows), _ZERO),
        total_cost=sum((r.total_cost for r in rows), _ZERO),
    )


def _group_by_department(rows: list[CostOfLabourRow]) -> list[CostOfLabourDepartmentGroup]:
    """Group per-employee cost rows by department, each with its own subtotal.

    Real departments come out in alphabetical order; the unassigned bucket
    (:data:`NO_DEPARTMENT_LABEL`) is placed last. Row order within a department
    is preserved (the caller already sorts by employee number).
    """
    by_dept: dict[str, list[CostOfLabourRow]] = {}
    for row in rows:
        label = row.department or NO_DEPARTMENT_LABEL
        by_dept.setdefault(label, []).append(row)
    ordered = sorted(label for label in by_dept if label != NO_DEPARTMENT_LABEL)
    if NO_DEPARTMENT_LABEL in by_dept:
        ordered.append(NO_DEPARTMENT_LABEL)
    return [
        CostOfLabourDepartmentGroup(
            department=label,
            rows=by_dept[label],
            subtotal=_cost_subtotal(by_dept[label], label),
        )
        for label in ordered
    ]


# =========================================================================== #
# E1 — Remittance / PD7A recap
# =========================================================================== #
def remittance_recap(
    tax_year: int,
    frequency: RemitterFrequency,
    *,
    db_path: Path | str | None = None,
) -> list[RemittanceSummary]:
    """Return the PD7A remittance recap (E1) — a thin read over the remittance service.

    Imported lines are excluded by default, already enforced by
    :func:`~payette.services.remittances.compute_remittances`. This reporting
    entry point exists so the UI has a single reporting seam; it adds no figures.
    """
    return compute_remittances(tax_year, frequency, db_path=db_path)


# =========================================================================== #
# E2 — T4 reconciliation
# =========================================================================== #
class T4ReconRow(BaseModel):
    """One employee's T4-vs-ledger reconciliation row (E2).

    Each ``*_ledger`` field is the summed pay-line figure; each ``box_*`` field
    is the stored T4 slip value; ``discrepancy`` is set when any *true* mismatch
    exists. Boxes 24/26 are compared against ``min(base, cap)`` — an over-cap
    employee having box 24/26 below raw earnings is **expected**, not flagged.

    Attributes:
        employee_number: Operator-assigned employee number.
        name: Full name.
        employment_income_ledger / box_14: Employment income.
        cpp_ledger / box_16: Employee CPP.
        cpp2_ledger / box_16a: Employee CPP2.
        ei_ledger / box_18: Employee EI.
        rpp_ledger / box_20: RPP (box 20 excludes the group-RRSP portion).
        income_tax_ledger / box_22: Income tax.
        union_dues_ledger / box_44: Union dues.
        charitable_ledger / box_46: Charitable donations.
        insurable_expected / box_24: EI insurable, capped at the year's MIE.
        pensionable_expected / box_26: CPP pensionable, capped at the YAMPE.
        discrepancy: ``True`` if any non-cap field mismatches its box.
    """

    model_config = ConfigDict(frozen=True)

    employee_number: str
    name: str
    employment_income_ledger: Decimal
    box_14: Decimal
    cpp_ledger: Decimal
    box_16: Decimal
    cpp2_ledger: Decimal
    box_16a: Decimal
    ei_ledger: Decimal
    box_18: Decimal
    rpp_ledger: Decimal
    box_20: Decimal
    income_tax_ledger: Decimal
    box_22: Decimal
    union_dues_ledger: Decimal
    box_44: Decimal
    charitable_ledger: Decimal
    box_46: Decimal
    insurable_expected: Decimal
    box_24: Decimal
    pensionable_expected: Decimal
    box_26: Decimal
    discrepancy: bool


class T4ReconReport(BaseModel):
    """The T4 reconciliation (E2): per-employee rows and a summary check.

    Attributes:
        tax_year: The reconciled year.
        rows: Per-employee reconciliation rows.
        any_discrepancy: ``True`` if any row has a true mismatch.
        slips_present: ``True`` if the year has stored ``t4_slip`` rows to compare
            against. ``False`` means Year-End has not been run yet (empty report,
            no rows) — the UI prompts the operator to run it first rather than the
            report materialising slips itself.
    """

    model_config = ConfigDict(frozen=True)

    tax_year: int
    rows: list[T4ReconRow]
    any_discrepancy: bool
    slips_present: bool = True


def t4_reconciliation(
    tax_year: int,
    *,
    maximums: AnnualMaximums | None = None,
    db_path: Path | str | None = None,
) -> T4ReconReport:
    """Reconcile the year's pay-line totals against the stored T4 slips (E2).

    The insurable/pensionable comparison honours the box-24/26 caps: an employee
    over the EI MIE / YAMPE has box 24/26 below raw earnings **by design**, so
    the report compares against ``min(base, cap)`` and flags only true mismatches
    (box 14/16/16A/18/20/22/44/46 not equal to the summed ledger figure).

    **Strictly read-only:** when no ``t4_slip`` rows exist for ``tax_year``
    this returns an empty report flagged ``slips_present=False`` — Year-End has not
    been run yet — so the UI dialog (``T4ReconciliationReportDialog``) can prompt the
    operator to run it first. It never materialises slips as a side effect of opening
    a report; slip generation stays in the year-end path
    (:func:`~payette.services.yearend.refresh_t4_slips`).

    Args:
        tax_year: The tax year to reconcile.
        maximums: The CPP/EI annual maximums supplying the box-24/26 caps. When
            ``None`` (the default) they are resolved from the active CRA edition
            (raising :class:`~payette.services.MaximumsUnavailableError` if no
            edition is available), mirroring
            :func:`~payette.services.yearend.refresh_t4_slips`. Only resolved when
            slips exist to compare against.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`T4ReconReport`. When no slips are stored yet the report has no
        rows and ``slips_present`` is ``False``.
    """
    slips = list_t4_slips(tax_year, db_path=db_path)
    if not slips:
        # No slips stored yet — Year-End has not been run. Return an empty,
        # read-only report so the UI can prompt "run Year-End first".
        return T4ReconReport(tax_year=tax_year, rows=[], any_discrepancy=False, slips_present=False)
    if maximums is None:
        maximums = resolve_maximums(tax_year, db_path=db_path)
    names = _employee_labels(db_path=db_path)

    # Sum ledger figures and insurable/pensionable bases per employee from lines.
    ledger = _ledger_totals_by_employee(tax_year, db_path=db_path)

    rows: list[T4ReconRow] = []
    any_discrepancy = False
    # Aggregate slips by employee (an employee may have per-province slips).
    slips_by_employee: dict[int, list[T4Slip]] = {}
    for slip in slips:
        slips_by_employee.setdefault(slip.employee_id, []).append(slip)

    for employee_id, emp_slips in slips_by_employee.items():
        boxes = _sum_slip_boxes(emp_slips)
        led = ledger.get(employee_id, _EMPTY_LEDGER)
        number, name = names.get(employee_id, ("", f"#{employee_id}"))
        insurable_expected = min(led["insurable_base"], maximums.ei_max_insurable)
        pensionable_expected = min(led["pensionable_base"], maximums.yampe)
        discrepancy = (
            led["employment_income"] != boxes["box_14"]
            or led["cpp"] != boxes["box_16"]
            or led["cpp2"] != boxes["box_16a"]
            or led["ei"] != boxes["box_18"]
            or led["rpp"] != boxes["box_20"]
            or led["income_tax"] != boxes["box_22"]
            or led["union_dues"] != boxes["box_44"]
            or led["charitable"] != boxes["box_46"]
            or insurable_expected != boxes["box_24"]
            or pensionable_expected != boxes["box_26"]
        )
        any_discrepancy = any_discrepancy or discrepancy
        rows.append(
            T4ReconRow(
                employee_number=number,
                name=name,
                employment_income_ledger=led["employment_income"],
                box_14=boxes["box_14"],
                cpp_ledger=led["cpp"],
                box_16=boxes["box_16"],
                cpp2_ledger=led["cpp2"],
                box_16a=boxes["box_16a"],
                ei_ledger=led["ei"],
                box_18=boxes["box_18"],
                rpp_ledger=led["rpp"],
                box_20=boxes["box_20"],
                income_tax_ledger=led["income_tax"],
                box_22=boxes["box_22"],
                union_dues_ledger=led["union_dues"],
                box_44=boxes["box_44"],
                charitable_ledger=led["charitable"],
                box_46=boxes["box_46"],
                insurable_expected=insurable_expected,
                box_24=boxes["box_24"],
                pensionable_expected=pensionable_expected,
                box_26=boxes["box_26"],
                discrepancy=discrepancy,
            )
        )
    rows.sort(key=lambda r: r.employee_number)
    return T4ReconReport(
        tax_year=tax_year, rows=rows, any_discrepancy=any_discrepancy, slips_present=True
    )


_EMPTY_LEDGER: dict[str, Decimal] = {
    "employment_income": _ZERO,
    "cpp": _ZERO,
    "cpp2": _ZERO,
    "ei": _ZERO,
    "rpp": _ZERO,
    "income_tax": _ZERO,
    "union_dues": _ZERO,
    "charitable": _ZERO,
    "insurable_base": _ZERO,
    "pensionable_base": _ZERO,
}


def _sum_slip_boxes(slips: list[T4Slip]) -> dict[str, Decimal]:
    """Sum the reconciled boxes across an employee's slips (per-province split)."""
    return {
        "box_14": sum((s.box_14_employment_income for s in slips), _ZERO),
        "box_16": sum((s.box_16_employee_cpp for s in slips), _ZERO),
        "box_16a": sum((s.box_16a_employee_cpp2 for s in slips), _ZERO),
        "box_18": sum((s.box_18_employee_ei for s in slips), _ZERO),
        "box_20": sum((s.box_20_rpp for s in slips), _ZERO),
        "box_22": sum((s.box_22_income_tax for s in slips), _ZERO),
        "box_24": sum((s.box_24_ei_insurable for s in slips), _ZERO),
        "box_26": sum((s.box_26_cpp_pensionable for s in slips), _ZERO),
        "box_44": sum((s.box_44_union_dues for s in slips), _ZERO),
        "box_46": sum((s.box_46_charitable_donations for s in slips), _ZERO),
    }


def _ledger_totals_by_employee(
    tax_year: int, *, db_path: Path | str | None = None
) -> dict[int, dict[str, Decimal]]:
    """Sum finalized pay-line figures per employee for a tax year (Decimal).

    Mirrors the T4 box bases: employment income (gross + bonus), each deduction,
    box-20 RPP (excluding the group-RRSP portion), and the EI-insurable /
    CPP-pensionable bases (per-line override, else gross + bonus). Native and
    imported finalized lines both feed the T4, so both are summed here.
    """
    start, end = _year_bounds(tax_year)
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            """
            SELECT pl.employee_id, pl.gross, pl.bonus, pl.federal_tax, pl.provincial_tax,
                   pl.cpp, pl.cpp2, pl.ei, pl.rpp, pl.group_rrsp, pl.union_dues,
                   pl.charitable_donations, pl.cpp_pensionable_earnings, pl.ei_insurable_earnings
            FROM pay_line pl
            JOIN pay_run pr ON pr.id = pl.pay_run_id
            WHERE pr.status = 'finalized'
              AND pr.pay_date BETWEEN ? AND ?
            """,
            (start, end),
        )
    totals: dict[int, dict[str, Decimal]] = {}
    for row in rows:
        employee_id = int(row["employee_id"])
        bucket = totals.setdefault(employee_id, dict.fromkeys(_EMPTY_LEDGER, _ZERO))
        earnings = decimal_from_text(row["gross"]) + decimal_from_text(row["bonus"])
        bucket["employment_income"] += earnings
        bucket["cpp"] += decimal_from_text(row["cpp"])
        bucket["cpp2"] += decimal_from_text(row["cpp2"])
        bucket["ei"] += decimal_from_text(row["ei"])
        bucket["rpp"] += decimal_from_text(row["rpp"]) - decimal_from_text(row["group_rrsp"])
        bucket["income_tax"] += decimal_from_text(row["federal_tax"]) + decimal_from_text(
            row["provincial_tax"]
        )
        bucket["union_dues"] += decimal_from_text(row["union_dues"])
        bucket["charitable"] += decimal_from_text(row["charitable_donations"])
        bucket["pensionable_base"] += _base_or_earnings(row["cpp_pensionable_earnings"], earnings)
        bucket["insurable_base"] += _base_or_earnings(row["ei_insurable_earnings"], earnings)
    return totals


# =========================================================================== #
# A2 — Per-employee detail (profile + run history + YTD)
# =========================================================================== #
class EmployeeDetailLine(BaseModel):
    """One pay line in an employee's detail history (A2).

    Attributes:
        pay_date: The run's pay date.
        pay_run_id: The originating run.
        origin: ``"native"`` or ``"imported"``.
        gross, bonus, federal_tax, provincial_tax, cpp, cpp2, ei, rpp,
        union_dues, other_deductions, net: The stored line figures.
    """

    model_config = ConfigDict(frozen=True)

    pay_date: date
    pay_run_id: int
    origin: str
    gross: Decimal
    bonus: Decimal
    federal_tax: Decimal
    provincial_tax: Decimal
    cpp: Decimal
    cpp2: Decimal
    ei: Decimal
    rpp: Decimal
    union_dues: Decimal
    other_deductions: Decimal
    net: Decimal


class EmployeeDetailReport(BaseModel):
    """One employee's profile + run history + YTD footer (A2).

    Attributes:
        employee: The full :class:`Employee` (the view drops PII on display).
        tax_year: The year covered.
        lines: Every pay line for the employee in the year, by pay date.
        ytd: The year-to-date line totals (finalized lines).
    """

    model_config = ConfigDict(frozen=True)

    employee: Employee
    tax_year: int
    lines: list[EmployeeDetailLine]
    ytd: YtdLineTotals


def employee_detail(
    employee_id: int,
    tax_year: int,
    *,
    include_imported: bool = True,
    db_path: Path | str | None = None,
) -> EmployeeDetailReport:
    """Assemble one employee's full-year detail (A2).

    Adds the missing cross-run read (every line for one employee in a year); the
    YTD footer comes from :func:`~payette.services.payruns.ytd_line_totals`.

    Args:
        employee_id: The employee to report.
        tax_year: The tax year.
        include_imported: Include imported lines (default ``True``).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`EmployeeDetailReport`.

    Raises:
        KeyError: If the employee does not exist.
    """
    employee = get_employee(employee_id, db_path=db_path)
    if employee is None:
        raise KeyError(f"employee {employee_id} not found")
    lines = _employee_lines(
        employee_id, tax_year, include_imported=include_imported, db_path=db_path
    )
    ytd = ytd_line_totals(employee_id, tax_year, date(tax_year, 12, 31), db_path=db_path)
    return EmployeeDetailReport(employee=employee, tax_year=tax_year, lines=lines, ytd=ytd)


def _employee_lines(
    employee_id: int,
    tax_year: int,
    *,
    include_imported: bool,
    db_path: Path | str | None = None,
) -> list[EmployeeDetailLine]:
    """Return every pay line for one employee in a tax year, by pay date (A2)."""
    start, end = _year_bounds(tax_year)
    origin_clause = "" if include_imported else "AND pl.origin = 'native'"
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"""
            SELECT pr.pay_date, pl.pay_run_id, pl.origin,
                   pl.gross, pl.bonus, pl.federal_tax, pl.provincial_tax,
                   pl.cpp, pl.cpp2, pl.ei, pl.rpp, pl.union_dues,
                   pl.other_deductions, pl.net
            FROM pay_line pl
            JOIN pay_run pr ON pr.id = pl.pay_run_id
            WHERE pl.employee_id = ?
              AND pr.pay_date BETWEEN ? AND ?
              {origin_clause}
            ORDER BY pr.pay_date ASC, pl.id ASC
            """,
            (employee_id, start, end),
        )
    return [
        EmployeeDetailLine(
            pay_date=date.fromisoformat(str(row["pay_date"])),
            pay_run_id=int(row["pay_run_id"]),
            origin=str(row["origin"]),
            gross=decimal_from_text(row["gross"]),
            bonus=decimal_from_text(row["bonus"]),
            federal_tax=decimal_from_text(row["federal_tax"]),
            provincial_tax=decimal_from_text(row["provincial_tax"]),
            cpp=decimal_from_text(row["cpp"]),
            cpp2=decimal_from_text(row["cpp2"]),
            ei=decimal_from_text(row["ei"]),
            rpp=decimal_from_text(row["rpp"]),
            union_dues=decimal_from_text(row["union_dues"]),
            other_deductions=decimal_from_text(row["other_deductions"]),
            net=decimal_from_text(row["net"]),
        )
        for row in rows
    ]


# =========================================================================== #
# B2 — Payroll summary (per period / range / YTD)
# =========================================================================== #
class PayrollSummaryRow(BaseModel):
    """One employee's summed figures over a range (B2).

    Attributes:
        employee_number: Operator-assigned employee number.
        name: Full name.
        origin_kind: ``"native"``, ``"imported"``, or ``"combined"`` — which
            subset this row totals (rows are split so the two are never merged
            silently).
        gross, bonus, federal_tax, provincial_tax, cpp, cpp2, ei, rpp,
        union_dues, other_deductions, net: Summed figures.
    """

    model_config = ConfigDict(frozen=True)

    employee_number: str
    name: str
    origin_kind: str
    gross: Decimal
    bonus: Decimal
    federal_tax: Decimal
    provincial_tax: Decimal
    cpp: Decimal
    cpp2: Decimal
    ei: Decimal
    rpp: Decimal
    union_dues: Decimal
    other_deductions: Decimal
    net: Decimal


class PayrollSummaryReport(BaseModel):
    """Payroll summary over a date range (B2), native/imported split.

    Attributes:
        start: Inclusive earliest pay date covered.
        end: Inclusive latest pay date covered.
        native_rows: Per-employee native totals.
        imported_rows: Per-employee imported totals (empty if excluded).
        native_total: Grand total of the native rows.
        imported_total: Grand total of the imported rows.
    """

    model_config = ConfigDict(frozen=True)

    start: date
    end: date
    native_rows: list[PayrollSummaryRow]
    imported_rows: list[PayrollSummaryRow]
    native_total: PayrollSummaryRow
    imported_total: PayrollSummaryRow


def payroll_summary(
    *,
    tax_year: int | None = None,
    start: date | None = None,
    end: date | None = None,
    pay_period: int | None = None,
    include_imported: bool = True,
    finalized_only: bool = True,
    db_path: Path | str | None = None,
) -> PayrollSummaryReport:
    """Aggregate runs over a date range into per-employee totals (B2).

    Native and imported figures are summed into separate row sets (never merged),
    each with its own grand total. Optionally restricts to one ``pay_period``
    frequency.

    Args:
        tax_year: Whole-year convenience for ``start``/``end``.
        start: Inclusive earliest pay date.
        end: Inclusive latest pay date.
        pay_period: Restrict to one pay-period frequency, or ``None`` for all.
        include_imported: Include the imported subset (default ``True``).
        finalized_only: Only finalized runs (default ``True``).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The :class:`PayrollSummaryReport`.
    """
    runs = _select_runs(
        tax_year=tax_year,
        start=start,
        end=end,
        include_imported=include_imported,
        finalized_only=finalized_only,
        db_path=db_path,
    )
    if pay_period is not None:
        runs = [r for r in runs if r.pay_period == pay_period]
    resolved_start, resolved_end = _resolve_bounds(tax_year, start, end, runs)
    names = _employee_labels(db_path=db_path)

    # Batch-load lines for all selected runs in one query (no per-run get_lines).
    lines_by_run = _lines_by_run([run.id for run in runs if run.id is not None], db_path=db_path)
    native: dict[int, dict[str, Decimal]] = {}
    imported: dict[int, dict[str, Decimal]] = {}
    for run in runs:
        assert run.id is not None
        target = native if run.origin == "native" else imported
        for line in lines_by_run.get(run.id, []):
            _accumulate_summary(target.setdefault(line.employee_id, _fresh_summary()), line)

    native_rows = _summary_rows(native, "native", names)
    imported_rows = _summary_rows(imported, "imported", names)
    return PayrollSummaryReport(
        start=resolved_start,
        end=resolved_end,
        native_rows=native_rows,
        imported_rows=imported_rows,
        native_total=_summary_total(native_rows, "native"),
        imported_total=_summary_total(imported_rows, "imported"),
    )


_SUMMARY_FIELDS: tuple[str, ...] = (
    "gross",
    "bonus",
    "federal_tax",
    "provincial_tax",
    "cpp",
    "cpp2",
    "ei",
    "rpp",
    "union_dues",
    "other_deductions",
    "net",
)


def _fresh_summary() -> dict[str, Decimal]:
    """A zeroed per-employee summary accumulator."""
    return dict.fromkeys(_SUMMARY_FIELDS, _ZERO)


def _accumulate_summary(bucket: dict[str, Decimal], line: PayLine) -> None:
    """Add a line's figures into a summary bucket."""
    bucket["gross"] += line.gross
    bucket["bonus"] += line.bonus
    bucket["federal_tax"] += line.federal_tax
    bucket["provincial_tax"] += line.provincial_tax
    bucket["cpp"] += line.cpp
    bucket["cpp2"] += line.cpp2
    bucket["ei"] += line.ei
    bucket["rpp"] += line.rpp
    bucket["union_dues"] += line.union_dues
    bucket["other_deductions"] += line.other_deductions
    bucket["net"] += line.net


def _summary_rows(
    acc: dict[int, dict[str, Decimal]],
    origin_kind: str,
    names: dict[int, tuple[str, str]],
) -> list[PayrollSummaryRow]:
    """Turn a per-employee accumulator into sorted summary rows."""
    rows: list[PayrollSummaryRow] = []
    for employee_id in sorted(acc, key=lambda eid: names.get(eid, ("", ""))[0]):
        number, name = names.get(employee_id, ("", f"#{employee_id}"))
        rows.append(
            PayrollSummaryRow(
                employee_number=number, name=name, origin_kind=origin_kind, **acc[employee_id]
            )
        )
    return rows


def _summary_total(rows: list[PayrollSummaryRow], origin_kind: str) -> PayrollSummaryRow:
    """Sum summary rows into a grand-total row."""
    totals = {field: sum((getattr(r, field) for r in rows), _ZERO) for field in _SUMMARY_FIELDS}
    return PayrollSummaryRow(employee_number="", name="Total", origin_kind=origin_kind, **totals)


# =========================================================================== #
# Shared run-selection / coercion helpers
# =========================================================================== #
def _select_runs(
    *,
    tax_year: int | None,
    start: date | None,
    end: date | None,
    include_imported: bool,
    finalized_only: bool,
    db_path: Path | str | None,
) -> list[PayRun]:
    """Return runs matching the date/origin/status filters, pay date ascending.

    Reads via :func:`~payette.services.payruns.list_runs` and filters in Python
    (a single employer's run count is small) — no SQL aggregation over money.
    """
    lo, hi = _date_window(tax_year, start, end)
    runs = list_runs(db_path=db_path)
    selected = [
        run
        for run in runs
        if (include_imported or run.origin == "native")
        and (not finalized_only or run.status == "finalized")
        and (lo is None or run.pay_date >= lo)
        and (hi is None or run.pay_date <= hi)
    ]
    selected.sort(key=lambda r: (r.pay_date, r.id or 0))
    return selected


def _lines_by_run(
    run_ids: list[int], *, db_path: Path | str | None = None
) -> dict[int, list[PayLine]]:
    """Batch-load every pay line for the given runs in one query, grouped by run.

    The aggregate reports (journal C1 / GL C2, cost of labour D1, payroll summary
    B2) previously called :func:`~payette.services.payruns.get_lines` once per run
    — each opening a fresh connection and re-asserting the connection PRAGMAs.
    This loads them all in a single parameterized query over ``pay_line`` filtered
    to the selected run ids, then groups by ``pay_run_id`` in Python (mirroring the
    single-query-then-group pattern of :func:`_ledger_totals_by_employee`).

    Lines are ordered ``pay_run_id`` then ``id`` ascending, so each run's list is
    in the same ``ORDER BY id ASC`` order :func:`get_lines` produced — the grouped
    result is byte-for-byte identical to per-run ``get_lines`` calls. Runs with no
    lines map to an empty list.

    Args:
        run_ids: The pay-run ids to load lines for.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A mapping of ``pay_run_id`` to its :class:`PayLine` list (empty per run
        with no lines).
    """
    grouped: dict[int, list[PayLine]] = {run_id: [] for run_id in run_ids}
    if not run_ids:
        return grouped
    placeholders = ", ".join("?" for _ in run_ids)
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_PAY_LINE_COLUMNS} FROM pay_line "
            f"WHERE pay_run_id IN ({placeholders}) "
            "ORDER BY pay_run_id ASC, id ASC",
            tuple(run_ids),
        )
    for row in rows:
        line = PayLine.from_row(row)
        grouped[line.pay_run_id].append(line)
    return grouped


def _date_window(
    tax_year: int | None, start: date | None, end: date | None
) -> tuple[date | None, date | None]:
    """Resolve (lo, hi) inclusive bounds from an explicit range or a tax year."""
    if start is not None or end is not None:
        return start, end
    if tax_year is not None:
        return date(tax_year, 1, 1), date(tax_year, 12, 31)
    return None, None


def _resolve_bounds(
    tax_year: int | None,
    start: date | None,
    end: date | None,
    runs: list[PayRun],
) -> tuple[date, date]:
    """Resolve display bounds, falling back to the runs' own date span."""
    lo, hi = _date_window(tax_year, start, end)
    if lo is None:
        lo = min((r.pay_date for r in runs), default=date(1900, 1, 1))
    if hi is None:
        hi = max((r.pay_date for r in runs), default=date(1900, 1, 1))
    return lo, hi


def _base_or_earnings(stored: object, earnings: Decimal) -> Decimal:
    """Return the stored pensionable/insurable base, or ``earnings`` when NULL."""
    if stored is None:
        return earnings
    return Decimal(str(stored))
