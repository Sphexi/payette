"""Money/serialization tests for the read-only reporting service.

Extra rigor on the money paths: the
double-entry journal balance invariant (``ΣDr == ΣCr``), the employer-side
postings, the native/imported split and default exclusion, the
**journal↔remittance reconciliation guarantee**, and the T4-reconciliation
box-24/26 cap nuance. Every figure is asserted **exactly** in
:class:`~decimal.Decimal`; the reports read stored figures and never recompute.

Finalized runs are seeded by inserting ``pay_run``/``pay_line`` rows through the
shared persistence helpers (mirroring ``tests/test_remittances.py``) so precise
round figures can be asserted.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute
from payette.engine.interface import AnnualMaximums
from payette.models import Employee
from payette.models.payrun import PayLine
from payette.services import (
    CRA_REMITTANCE_ACCOUNTS,
    MONTHLY,
    build_journal_entry,
    compute_remittances,
    cost_of_labour,
    create_employee,
    employee_detail,
    employee_roster,
    general_ledger,
    payroll_journal,
    payroll_register,
    payroll_summary,
    remittance_recap,
    t4_reconciliation,
    trial_balance,
)
from payette.services.payruns import get_lines, get_run, insert_pay_line
from payette.services.reporting import (
    ACCT_CPP,
    ACCT_EI,
    ACCT_EMPLOYER_CPP,
    ACCT_EMPLOYER_EI,
    ACCT_NET,
    ACCT_WAGES,
)
from payette.services.yearend import list_t4_slips, refresh_t4_slips

TAX_YEAR = 2026

# One representative line, figures chosen so per-period sums are trivial.
# employer_cpp == cpp, employer_cpp2 == cpp2, employer_ei == ei x 1.4.
_GROSS = Decimal("1000.00")
_BONUS = Decimal("0.00")
_FED = Decimal("100.00")
_PROV = Decimal("50.00")
_CPP = Decimal("55.00")
_CPP2 = Decimal("0.00")
_EI = Decimal("16.00")
_RPP = Decimal("0.00")
_UNION = Decimal("0.00")
_OTHER = Decimal("0.00")
_EMPLOYER_EI = Decimal("22.40")  # 16.00 x 1.4
_NET = Decimal("779.00")  # 1000 - 100 - 50 - 55 - 0 - 16

# Generous maximums so base cases are not capped; a capped case overrides these.
_HIGH_MAX = AnnualMaximums(
    ympe=Decimal("74600.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("85000.00"),
    ei_max_insurable=Decimal("65700.00"),
    qpip_max_insurable=Decimal("98000.00"),
)


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    """Create one active salaried employee and return its id."""
    return _make_employee(initialized_db, "E001", "Jane", "Doe", sin="046454286")


def _make_employee(
    db_path: Path,
    number: str,
    first: str,
    last: str,
    *,
    sin: str,
    status: str = "active",
    department: str | None = None,
) -> int:
    """Create an employee and return its id."""
    employee = create_employee(
        Employee(
            employee_number=number,
            first_name=first,
            last_name=last,
            sin=sin,
            date_of_birth=date(1990, 3, 4),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=_GROSS,
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            status=status,
            department=department,
        ),
        db_path=db_path,
    )
    assert employee.id is not None
    return employee.id


def _line(
    employee_id: int,
    run_id: int,
    *,
    origin: str = "native",
    gross: Decimal = _GROSS,
    bonus: Decimal = _BONUS,
    federal_tax: Decimal = _FED,
    provincial_tax: Decimal = _PROV,
    cpp: Decimal = _CPP,
    cpp2: Decimal = _CPP2,
    ei: Decimal = _EI,
    rpp: Decimal = _RPP,
    union_dues: Decimal = _UNION,
    other_deductions: Decimal = _OTHER,
) -> PayLine:
    """Build a reconciling pay line; employer-side zero for imported."""
    net = (
        gross
        + bonus
        - federal_tax
        - provincial_tax
        - cpp
        - cpp2
        - ei
        - rpp
        - union_dues
        - other_deductions
    )
    native = origin == "native"
    return PayLine(
        pay_run_id=run_id,
        employee_id=employee_id,
        origin=origin,
        gross=gross,
        bonus=bonus,
        federal_tax=federal_tax,
        provincial_tax=provincial_tax,
        cpp=cpp,
        cpp2=cpp2,
        ei=ei,
        rpp=rpp,
        union_dues=union_dues,
        other_deductions=other_deductions,
        net=net,
        employer_cpp=cpp if native else Decimal("0"),
        employer_cpp2=cpp2 if native else Decimal("0"),
        employer_ei=(ei * Decimal("1.4")).quantize(Decimal("0.01")) if native else Decimal("0"),
        td1_federal_claim_code=1,
        td1_provincial_claim_code=1,
        province_of_employment="ON",
    )


def _insert_run(
    db_path: Path,
    *,
    pay_date: date,
    lines: list[dict],
    origin: str = "native",
    status: str = "finalized",
    pay_period: int = 12,
) -> int:
    """Insert a run and its lines (each ``lines`` dict is ``_line`` kwargs)."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, edition_id, "
                " origin, import_batch_id, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_period,
                    None,
                    origin,
                    None,
                    status,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            assert run_id is not None
            for spec in lines:
                insert_pay_line(conn, _line(run_id=run_id, origin=origin, **spec))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return run_id


# ── A1 Roster ───────────────────────────────────────────────────────────────


def test_roster_filters_and_excludes_pii(initialized_db: Path) -> None:
    _make_employee(initialized_db, "E001", "Jane", "Doe", sin="046454286")
    _make_employee(initialized_db, "E002", "John", "Roe", sin="193456787", status="terminated")

    all_rows = employee_roster(db_path=initialized_db)
    assert [r.employee_number for r in all_rows] == ["E001", "E002"]
    # RosterRow structurally carries no SIN/DOB/banking.
    assert not any(hasattr(r, "sin") for r in all_rows)

    active = employee_roster(status_filter="active", db_path=initialized_db)
    assert [r.employee_number for r in active] == ["E001"]
    terminated = employee_roster(status_filter="terminated", db_path=initialized_db)
    assert [r.name for r in terminated] == ["John Roe"]


def test_roster_rejects_bad_filter(initialized_db: Path) -> None:
    with pytest.raises(ValueError, match="status_filter"):
        employee_roster(status_filter="nope", db_path=initialized_db)


# ── B1 Payroll register ───────────────────────────────────────────────────────


def test_register_rows_and_totals(initialized_db: Path, employee_id: int) -> None:
    run_id = _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 1, 15),
        lines=[{"employee_id": employee_id}, {"employee_id": employee_id}],
    )
    report = payroll_register(run_id, db_path=initialized_db)
    assert len(report.rows) == 2
    assert report.totals.gross == _GROSS * 2
    assert report.totals.net == _NET * 2
    assert report.totals.income_tax == (_FED + _PROV) * 2
    assert report.totals.employer_ei == _EMPLOYER_EI * 2


def test_register_missing_run_raises(initialized_db: Path) -> None:
    with pytest.raises(KeyError):
        payroll_register(999, db_path=initialized_db)


# ── C1 Journal balance + employer postings ────────────────────────────────────


def test_journal_entry_balances(initialized_db: Path, employee_id: int) -> None:
    run_id = _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    run = get_run(run_id, db_path=initialized_db)
    assert run is not None
    entry = build_journal_entry(run, get_lines(run_id, db_path=initialized_db))
    assert entry.is_balanced
    assert entry.total_debit == entry.total_credit
    # Wages debit == gross + bonus; net credit == net.
    debit_by_account = {p.account: p.debit for p in entry.postings if p.debit}
    credit_by_account = {p.account: p.credit for p in entry.postings}
    assert debit_by_account[ACCT_WAGES] == _GROSS + _BONUS
    assert credit_by_account[ACCT_NET] == _NET


def test_journal_employer_postings_share_cra_payable(
    initialized_db: Path, employee_id: int
) -> None:
    run_id = _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    run = get_run(run_id, db_path=initialized_db)
    assert run is not None
    lines = get_lines(run_id, db_path=initialized_db)

    with_er = build_journal_entry(run, lines, include_employer=True)
    # CPP payable is credited BOTH the employee and employer share.
    cpp_credit = sum(p.credit for p in with_er.postings if p.account == ACCT_CPP)
    assert cpp_credit == _CPP * 2  # employer_cpp == cpp
    ei_credit = sum(p.credit for p in with_er.postings if p.account == ACCT_EI)
    assert ei_credit == _EI + _EMPLOYER_EI
    # Employer expense postings are present.
    assert any(p.account == ACCT_EMPLOYER_CPP and p.debit == _CPP for p in with_er.postings)
    assert any(p.account == ACCT_EMPLOYER_EI and p.debit == _EMPLOYER_EI for p in with_er.postings)
    assert with_er.is_balanced

    without_er = build_journal_entry(run, lines, include_employer=False)
    assert all(p.account not in (ACCT_EMPLOYER_CPP, ACCT_EMPLOYER_EI) for p in without_er.postings)
    # Employee block still balances on its own.
    assert without_er.is_balanced


def test_journal_default_excludes_imported(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 2, 15),
        lines=[{"employee_id": employee_id}],
        origin="imported",
    )
    default = payroll_journal(tax_year=TAX_YEAR, db_path=initialized_db)
    assert [e.origin for e in default.entries] == ["native"]

    with_imported = payroll_journal(
        tax_year=TAX_YEAR, include_imported=True, db_path=initialized_db
    )
    assert [e.origin for e in with_imported.entries] == ["native", "imported"]
    # Imported entry is flagged and still balances.
    assert all(e.is_balanced for e in with_imported.entries)


def test_journal_excludes_draft_runs(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 1, 15),
        lines=[{"employee_id": employee_id}],
        status="draft",
    )
    report = payroll_journal(tax_year=TAX_YEAR, db_path=initialized_db)
    assert report.entries == []


# ── Reconciliation guarantee: journal ↔ remittance recap ──────────────────────


def test_journal_reconciles_with_remittance_recap(initialized_db: Path, employee_id: int) -> None:
    """Σ(CRA-payable credits, native, in a period) == remittance recap total."""
    # Two native runs in January (one monthly remittance period).
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 10), lines=[{"employee_id": employee_id}]
    )
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 24), lines=[{"employee_id": employee_id}]
    )
    # A native run in February (a different period) — must not bleed in.
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 2, 14), lines=[{"employee_id": employee_id}]
    )
    # An imported January run — excluded from remittances and from the
    # native journal sum below.
    _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 1, 20),
        lines=[{"employee_id": employee_id}],
        origin="imported",
    )

    summaries = remittance_recap(TAX_YEAR, MONTHLY, db_path=initialized_db)
    january = next(s for s in summaries if s.period.period_start.month == 1)

    journal = payroll_journal(tax_year=TAX_YEAR, db_path=initialized_db)
    jan_credits = Decimal("0")
    for entry in journal.entries:
        if entry.origin == "native" and entry.pay_date.month == 1:
            for posting in entry.postings:
                if posting.account in CRA_REMITTANCE_ACCOUNTS:
                    jan_credits += posting.credit

    assert january.total_remittance == jan_credits
    # Sanity: the expected total for two January native lines.
    expected = (_FED + _PROV) + (_CPP + _CPP) + (_EI + _EMPLOYER_EI)
    assert january.total_remittance == expected * 2


def test_compute_remittances_matches_recap_wrapper(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 3, 15), lines=[{"employee_id": employee_id}]
    )
    assert remittance_recap(TAX_YEAR, MONTHLY, db_path=initialized_db) == compute_remittances(
        TAX_YEAR, MONTHLY, db_path=initialized_db
    )


# ── C2 General ledger ─────────────────────────────────────────────────────────


def test_general_ledger_running_balance_and_totals(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 2, 15), lines=[{"employee_id": employee_id}]
    )
    gl = general_ledger(tax_year=TAX_YEAR, db_path=initialized_db)
    accounts = {g.account: g for g in gl.groups}

    wages = accounts[ACCT_WAGES]
    # Two runs, wages debited each; running balance ends at 2 * gross.
    assert wages.total_debit == _GROSS * 2
    assert wages.closing_balance == _GROSS * 2
    assert wages.lines[-1].balance == _GROSS * 2

    # The CPP payable holds employee + employer share, credited (negative balance).
    cpp = accounts[ACCT_CPP]
    assert cpp.total_credit == _CPP * 4  # 2 runs x (ee + er)
    assert cpp.closing_balance == -(_CPP * 4)

    # GL is derived from the same postings as the journal — debits and credits
    # across all accounts each equal the journal grand totals.
    journal = payroll_journal(tax_year=TAX_YEAR, db_path=initialized_db)
    assert sum(g.total_debit for g in gl.groups) == journal.grand_total_debit
    assert sum(g.total_credit for g in gl.groups) == journal.grand_total_credit


# ── C3 Trial balance ──────────────────────────────────────────────────────────


def test_trial_balance_balances_and_places_accounts(initialized_db: Path, employee_id: int) -> None:
    """ΣDr == ΣCr, with wages (expense) on the debit side and a CPP payable
    (liability) on the credit side; every account sits in exactly one column."""
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 2, 15), lines=[{"employee_id": employee_id}]
    )
    report = trial_balance(tax_year=TAX_YEAR, db_path=initialized_db)
    # A trial balance must balance — exactly, in Decimal.
    assert report.total_debit == report.total_credit
    assert report.total_debit > Decimal("0")

    rows = {r.account: r for r in report.rows}
    # Wages is an expense: its debit-positive closing balance lands on the debit side.
    wages = rows[ACCT_WAGES]
    assert wages.debit == _GROSS * 2
    assert wages.credit == Decimal("0")
    # The CPP payable is a liability: credit-positive, on the credit side.
    cpp = rows[ACCT_CPP]
    assert cpp.credit == _CPP * 4  # 2 runs x (employee + employer share)
    assert cpp.debit == Decimal("0")
    # Every account sits in exactly one column.
    for row in report.rows:
        assert row.debit == Decimal("0") or row.credit == Decimal("0")


def test_trial_balance_ties_to_general_ledger(initialized_db: Path, employee_id: int) -> None:
    """Same accounts, same order; each row is the GL closing balance split into a
    single Dr/Cr column with no recomputation."""
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    gl = general_ledger(tax_year=TAX_YEAR, db_path=initialized_db)
    tb = trial_balance(tax_year=TAX_YEAR, db_path=initialized_db)
    assert [r.account for r in tb.rows] == [g.account for g in gl.groups]
    for tb_row, gl_group in zip(tb.rows, gl.groups, strict=True):
        assert tb_row.debit - tb_row.credit == gl_group.closing_balance


def test_trial_balance_over_cap_line_still_balances(initialized_db: Path) -> None:
    """A large/over-cap line feeds stored figures straight through — the trial
    balance still balances exactly (it reads GL balances, never re-caps)."""
    emp = _make_employee(initialized_db, "E001", "High", "Earner", sin="046454286")
    _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 6, 15),
        lines=[
            {
                "employee_id": emp,
                "gross": Decimal("50000.00"),
                "cpp": Decimal("100.00"),
                "ei": Decimal("100.00"),
            }
        ],
    )
    report = trial_balance(tax_year=TAX_YEAR, db_path=initialized_db)
    assert report.total_debit == report.total_credit


# ── D1 Cost of labour ─────────────────────────────────────────────────────────


def test_cost_of_labour_total(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    report = cost_of_labour(tax_year=TAX_YEAR, db_path=initialized_db)
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.earnings == _GROSS
    assert row.employer_cpp == _CPP
    assert row.employer_ei == _EMPLOYER_EI
    assert row.total_cost == _GROSS + _CPP + _CPP2 + _EMPLOYER_EI
    assert report.total.total_cost == row.total_cost
    # The default report carries no department grouping (byte-identical to before).
    assert report.by_department is False
    assert report.groups == []


def test_cost_of_labour_by_department_subtotals(initialized_db: Path) -> None:
    """Per-department subtotals (exact Decimal), with the unassigned employee
    grouped last under "(no department)"."""
    eng = _make_employee(
        initialized_db, "E001", "Ann", "Eng", sin="046454286", department="Engineering"
    )
    sales = _make_employee(
        initialized_db, "E002", "Bob", "Sales", sin="193456787", department="Sales"
    )
    # A second Engineering employee so a department subtotal sums more than one row.
    eng2 = _make_employee(
        initialized_db, "E003", "Cy", "Eng", sin="046454286", department="Engineering"
    )
    # An employee with no department → the "(no department)" bucket.
    none_dept = _make_employee(initialized_db, "E004", "Dot", "None", sin="193456787")

    # Distinct pay dates: only one finalized native run per pay date is allowed
    # (idx_pay_run_native_finalized). All four fall in the same tax year.
    for day, emp in enumerate((eng, sales, eng2, none_dept), start=1):
        _insert_run(initialized_db, pay_date=date(TAX_YEAR, 1, day), lines=[{"employee_id": emp}])

    report = cost_of_labour(tax_year=TAX_YEAR, by_department=True, db_path=initialized_db)
    assert report.by_department is True
    # Real departments alphabetical, the unassigned bucket last.
    assert [g.department for g in report.groups] == ["Engineering", "Sales", "(no department)"]

    one_cost = _GROSS + _CPP + _CPP2 + _EMPLOYER_EI
    eng_group, sales_group, none_group = report.groups
    # Engineering has two employees; its subtotal is exactly twice one line.
    assert [r.employee_number for r in eng_group.rows] == ["E001", "E003"]
    assert eng_group.subtotal.earnings == _GROSS * 2
    assert eng_group.subtotal.total_cost == one_cost * 2
    # Sales and the unassigned bucket each hold a single employee.
    assert sales_group.subtotal.total_cost == one_cost
    assert [r.employee_number for r in none_group.rows] == ["E004"]
    assert none_group.subtotal.total_cost == one_cost
    # The grand total is unchanged by grouping — four lines.
    assert report.total.total_cost == one_cost * 4
    # Every per-employee row carries its employee's department.
    row_depts = {r.employee_number: r.department for r in report.rows}
    assert row_depts == {
        "E001": "Engineering",
        "E003": "Engineering",
        "E002": "Sales",
        "E004": None,
    }


# ── A2 Employee detail ────────────────────────────────────────────────────────


def test_employee_detail_lines_and_ytd(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 2, 15), lines=[{"employee_id": employee_id}]
    )
    report = employee_detail(employee_id, TAX_YEAR, db_path=initialized_db)
    assert [line.pay_date for line in report.lines] == [
        date(TAX_YEAR, 1, 15),
        date(TAX_YEAR, 2, 15),
    ]
    assert report.ytd.gross == _GROSS * 2
    assert report.ytd.net == _NET * 2


def test_employee_detail_missing_employee_raises(initialized_db: Path) -> None:
    with pytest.raises(KeyError):
        employee_detail(999, TAX_YEAR, db_path=initialized_db)


# ── B2 Payroll summary ────────────────────────────────────────────────────────


def test_payroll_summary_splits_native_and_imported(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 1, 15), lines=[{"employee_id": employee_id}]
    )
    _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 2, 15),
        lines=[{"employee_id": employee_id}],
        origin="imported",
    )
    report = payroll_summary(tax_year=TAX_YEAR, db_path=initialized_db)
    assert report.native_total.gross == _GROSS
    assert report.imported_total.gross == _GROSS
    # Native and imported are never merged into one row set.
    assert all(r.origin_kind == "native" for r in report.native_rows)
    assert all(r.origin_kind == "imported" for r in report.imported_rows)

    native_only = payroll_summary(tax_year=TAX_YEAR, include_imported=False, db_path=initialized_db)
    assert native_only.imported_rows == []


# ── E2 T4 reconciliation (cap nuance) ─────────────────────────────────────────


def test_t4_reconciliation_read_only_when_no_slips(initialized_db: Path, employee_id: int) -> None:
    """With no stored T4 slips the reconciliation is empty and strictly
    read-only — it must NOT materialise slips as a side effect, and flags
    ``slips_present=False`` so the UI can prompt "run Year-End first"."""
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 6, 15), lines=[{"employee_id": employee_id}]
    )
    report = t4_reconciliation(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert report.rows == []
    assert not report.slips_present
    assert not report.any_discrepancy
    # The report wrote nothing — Year-End is the only slip-generating path.
    assert list_t4_slips(TAX_YEAR, db_path=initialized_db) == []


def test_t4_reconciliation_clean(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 6, 15), lines=[{"employee_id": employee_id}]
    )
    # Year-End generates the slips; the reconciliation only reads them.
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    report = t4_reconciliation(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert report.slips_present
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row.employment_income_ledger == row.box_14 == _GROSS
    assert row.cpp_ledger == row.box_16 == _CPP
    assert not row.discrepancy
    assert not report.any_discrepancy


def test_t4_reconciliation_cap_is_expected_not_flagged(initialized_db: Path) -> None:
    """An over-cap employee has box 24/26 = cap — expected, not a discrepancy."""
    emp = _make_employee(initialized_db, "E001", "High", "Earner", sin="046454286")
    big = Decimal("50000.00")
    _insert_run(
        initialized_db,
        pay_date=date(TAX_YEAR, 6, 15),
        lines=[
            {"employee_id": emp, "gross": big, "cpp": Decimal("100.00"), "ei": Decimal("100.00")}
        ],
    )
    small_cap = AnnualMaximums(
        ympe=Decimal("74600.00"),
        cpp_basic_exemption=Decimal("3500.00"),
        yampe=Decimal("30000.00"),  # box-26 cap below the 50k base
        ei_max_insurable=Decimal("20000.00"),  # box-24 cap below the 50k base
        qpip_max_insurable=Decimal("98000.00"),
    )
    refresh_t4_slips(TAX_YEAR, maximums=small_cap, db_path=initialized_db)
    report = t4_reconciliation(TAX_YEAR, maximums=small_cap, db_path=initialized_db)
    row = report.rows[0]
    # Caps bit: box 24/26 are the caps, below raw earnings.
    assert row.box_24 == Decimal("20000.00")
    assert row.box_26 == Decimal("30000.00")
    assert row.insurable_expected == Decimal("20000.00")
    assert row.pensionable_expected == Decimal("30000.00")
    assert row.employment_income_ledger == big
    # The cap is treated as expected — no discrepancy from box 24/26.
    assert not row.discrepancy


def test_t4_reconciliation_flags_true_mismatch(initialized_db: Path, employee_id: int) -> None:
    _insert_run(
        initialized_db, pay_date=date(TAX_YEAR, 6, 15), lines=[{"employee_id": employee_id}]
    )
    # Compute + persist slips (Year-End), then tamper with a stored box to force a
    # mismatch — the reconciliation itself no longer writes slips.
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    with connect(initialized_db) as conn:
        execute(
            conn,
            "UPDATE t4_slip SET box_14_employment_income = ? WHERE employee_id = ?",
            ("1234.00", employee_id),
        )
    report = t4_reconciliation(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    row = report.rows[0]
    assert row.box_14 == Decimal("1234.00")
    assert row.employment_income_ledger == _GROSS
    assert row.discrepancy
    assert report.any_discrepancy
