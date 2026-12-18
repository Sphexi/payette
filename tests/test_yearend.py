"""Tests for the year-end T4 service, box mapping, and CRA XML.

Covers, against the isolated migrated test database:

* box mapping from finalized native **and** imported lines, with reconciliation
  to the underlying pay lines;
* the box 24 (EI insurable) / box 26 (CPP pensionable) annual caps;
* the T4 Summary totals and employer-portion boxes;
* persistence (upsert) and re-computation;
* the CRA filing XML — **validated against the vendored CRA XSD** as the
  acceptance gate, skipped only where ``xmlschema`` or the schema files
  are unavailable so the suite still runs elsewhere.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute
from payette.engine.interface import AnnualMaximums
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.models.t4 import T4Slip
from payette.services import (
    MissingT4FilingInfoError,
    create_employee,
    get_employee,
    list_t4_slips,
    save_employer,
)
from payette.services.payruns import insert_pay_line
from payette.services.yearend import (
    MaximumsUnavailableError,
    NoSlipsError,
    T4ExemptionInconsistencyError,
    T4QuebecInconsistencyError,
    _guard_quebec_boxes,
    assemble_t4_xml,
    compute_t4_slips,
    refresh_t4_slips,
    resolve_maximums,
    set_eligible_psw_income,
    set_pension_adjustment,
)

TAX_YEAR = 2025

# Generous maximums so the base cases are not capped; individual tests override
# with small maximums to exercise the box 24/26 caps.
_HIGH_MAX = AnnualMaximums(
    ympe=Decimal("1000000.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("1000000.00"),
    ei_max_insurable=Decimal("1000000.00"),
    qpip_max_insurable=Decimal("1000000.00"),
)


def _make_employee(
    number: str,
    sin: str,
    *,
    first: str = "Jane",
    last: str = "Doe",
    dental: int | None = 2,
    cpp_exempt_reason: str = "none",
    ei_exempt_reason: str = "none",
    cpt30_effective_date: date | None = None,
    employment_code: int | None = None,
) -> int:
    employee = create_employee(
        Employee(
            employee_number=number,
            first_name=first,
            last_name=last,
            sin=sin,
            date_of_birth=date(1985, 6, 15),
            province_of_employment="ON",
            pay_period=12,
            pay_rate=Decimal("5000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            address_line1="9 Elm Ave",
            city="Ottawa",
            province="ON",
            postal_code="K1A0A6",
            dental_benefit_code=dental,
            cpp_exempt_reason=cpp_exempt_reason,
            ei_exempt_reason=ei_exempt_reason,
            cpt30_effective_date=cpt30_effective_date,
            employment_code=employment_code,
        )
    )
    assert employee.id is not None
    return employee.id


def _line(employee_id: int, run_id: int, **over: Decimal) -> PayLine:
    base: dict[str, object] = {
        "pay_run_id": run_id,
        "employee_id": employee_id,
        "origin": "native",
        "gross": Decimal("5000.00"),
        "bonus": Decimal("0"),
        "federal_tax": Decimal("700.00"),
        "provincial_tax": Decimal("300.00"),
        "cpp": Decimal("300.00"),
        "cpp2": Decimal("0"),
        "ei": Decimal("80.00"),
        "rpp": Decimal("50.00"),
        "union_dues": Decimal("25.00"),
        "other_deductions": Decimal("0"),
        "net": Decimal("3545.00"),
        "employer_cpp": Decimal("300.00"),
        "employer_cpp2": Decimal("0"),
        "employer_ei": Decimal("112.00"),
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
        "province_of_employment": "ON",
    }
    base.update(over)
    return PayLine(**base)  # type: ignore[arg-type]


def _insert_run(
    db_path: Path,
    employee_id: int,
    lines: list[dict[str, Decimal]],
    *,
    pay_date: date,
    origin: str = "native",
    status: str = "finalized",
) -> int:
    """Insert a run (native or imported) with the given lines; return its id."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    12,
                    origin,
                    status,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            assert run_id is not None
            for over in lines:
                insert_pay_line(conn, _line(employee_id, run_id, origin=origin, **over))  # type: ignore[arg-type]
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return run_id


def _insert_multi_run(
    db_path: Path,
    entries: list[tuple[int, dict[str, Decimal]]],
    *,
    pay_date: date,
) -> int:
    """Insert one finalized native run holding a line per (employee_id, overrides)."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, ?, 'native', 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    12,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            assert run_id is not None
            for employee_id, over in entries:
                insert_pay_line(conn, _line(employee_id, run_id, **over))  # type: ignore[arg-type]
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return run_id


def _employer_with_filing_info() -> Employer:
    return Employer(
        legal_name="Acme Widgets Ltd",
        operating_name="Acme Widgets",
        business_number="123456789",
        rp_account="123456789RP0001",
        address_line1="1 Industrial Rd",
        city="Ottawa",
        province="ON",
        postal_code="K1A0A6",
        contact_name="Jane Manager",
        contact_email="payroll@acme.example",
        contact_phone="(613) 555-1234",
        # The standard test lines carry RPP contributions (box 20), so a box-50
        # RPP/DPSP registration number is required to file (A1 guard).
        rpp_dpsp_registration_number="1234567",
    )


# ── Box mapping & reconciliation ─────────────────────────────────────────────


def test_boxes_reconcile_to_lines(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [{"bonus": Decimal("1000.00")}, {}],  # two months, one with a bonus
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, portions = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)

    assert len(slips) == 1
    slip = slips[0]
    # box 14 = Σ(gross + bonus) = (5000+1000) + 5000
    assert slip.box_14_employment_income == Decimal("11000.00")
    assert slip.box_16_employee_cpp == Decimal("600.00")
    assert slip.box_18_employee_ei == Decimal("160.00")
    assert slip.box_20_rpp == Decimal("100.00")
    assert slip.box_22_income_tax == Decimal("2000.00")  # (700+300) x2
    assert slip.box_44_union_dues == Decimal("50.00")
    # box 24/26 uncapped == Σ earnings
    assert slip.box_24_ei_insurable == Decimal("11000.00")
    assert slip.box_26_cpp_pensionable == Decimal("11000.00")
    assert portions.employer_cpp == Decimal("600.00")
    assert portions.employer_ei == Decimal("224.00")


def test_native_and_imported_lines_both_feed_t4(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31), origin="native")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 2, 28), origin="imported")
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert slips[0].box_14_employment_income == Decimal("10000.00")  # native + imported


def test_draft_runs_excluded(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31), status="draft")
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert slips == []


def test_box_24_26_caps_applied(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [{"gross": Decimal("90000.00"), "net": Decimal("88545.00")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    capped = AnnualMaximums(
        ympe=Decimal("74600.00"),
        cpp_basic_exemption=Decimal("3500.00"),
        yampe=Decimal("85000.00"),
        ei_max_insurable=Decimal("65700.00"),
        qpip_max_insurable=Decimal("98000.00"),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, capped, db_path=initialized_db)
    slip = slips[0]
    assert slip.box_14_employment_income == Decimal("90000.00")  # not capped
    assert slip.box_24_ei_insurable == Decimal("65700.00")  # capped at EI MIE
    # Box 26 caps at the YAMPE (additional maximum pensionable earnings, RC4120
    # Rev.25), NOT the YMPE first ceiling.
    assert slip.box_26_cpp_pensionable == Decimal("85000.00")


def test_multiple_employees_sorted_and_summary(initialized_db: Path) -> None:
    e1 = _make_employee("E001", "046454286", last="Alpha")
    e2 = _make_employee("E002", "193456787", last="Beta")
    _insert_multi_run(initialized_db, [(e1, {}), (e2, {})], pay_date=date(TAX_YEAR, 1, 31))

    _slips, summary = refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert summary.slip_count == 2
    assert summary.total_employment_income == Decimal("10000.00")
    assert summary.total_income_tax == Decimal("2000.00")
    assert summary.employer_cpp == Decimal("600.00")
    # box 80 = employee CPP+CPP2+EI+tax + employer CPP+CPP2+EI
    expected_80 = (
        summary.total_employee_cpp
        + summary.total_employee_cpp2
        + summary.total_employee_ei
        + summary.total_income_tax
        + summary.employer_cpp
        + summary.employer_cpp2
        + summary.employer_ei
    )
    assert summary.total_reported_deductions == expected_80


def test_refresh_persists_and_is_idempotent(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)  # re-run
    stored = list_t4_slips(TAX_YEAR, db_path=initialized_db)
    assert len(stored) == 1  # upsert, not duplicate
    assert stored[0].box_14_employment_income == Decimal("5000.00")


def test_resolve_maximums_without_edition_raises(initialized_db: Path) -> None:
    with pytest.raises(MaximumsUnavailableError):
        resolve_maximums(TAX_YEAR, db_path=initialized_db)


# ── CRA filing XML ───────────────────────────────────────────────────────────


def test_assemble_xml_requires_filing_info(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(Employer(legal_name="Acme"), db_path=initialized_db)  # no RP account
    with pytest.raises(MissingT4FilingInfoError):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_assemble_xml_no_slips_raises(initialized_db: Path) -> None:
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    with pytest.raises(NoSlipsError):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_assemble_xml_requires_dental_code(initialized_db: Path) -> None:
    emp = _make_employee("E001", "046454286", dental=None)  # box 45 not recorded
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    with pytest.raises(MissingT4FilingInfoError, match="dental"):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_xml_validates_against_cra_xsd(initialized_db: Path, tmp_path: Path) -> None:
    """Acceptance gate: generated T4 XML validates against the vendored CRA XSD."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")

    e1 = _make_employee("E001", "046454286", last="Alpha")
    e2 = _make_employee("E002", "193456787", last="Beta")
    _insert_multi_run(
        initialized_db,
        [(e1, {"bonus": Decimal("500.00")}), (e2, {})],
        pay_date=date(TAX_YEAR, 6, 30),
    )
    save_employer(_employer_with_filing_info(), db_path=initialized_db)

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)

    schema = xmlschema.XMLSchema(str(schema_path))
    schema.validate(xml_bytes)  # raises on any schema violation — the gate

    # Slip bn must equal summary bn (schema keyref) and the year must appear.
    assert return_data.summary.account_bn == return_data.slips[0].account_bn
    assert b"<tx_yr>2025</tx_yr>" in xml_bytes
    assert b"<slp_cnt>2</slp_cnt>" in xml_bytes
    assert b"<empr_dntl_ben_rpt_cd>2</empr_dntl_ben_rpt_cd>" in xml_bytes  # box 45


def test_slip_count_includes_other_information_overflow(initialized_db: Path) -> None:
    """More than 6 Other Information codes spill to a continuation slip, so
    ``slp_cnt`` must count the physical slips filed (primary + overflow), not the
    per-employee count. A single employee here produces two slips."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)

    # Seven pure-Other-Information benefits (no box-14 / CPP / EI effect) → the
    # ≤6-per-slip rule spills them as 6 + 1, yielding a primary + one continuation.
    with connect(initialized_db) as conn:
        line_id = conn.execute("SELECT id FROM pay_line").fetchone()[0]
        conn.execute("BEGIN")
        for code in (30, 31, 32, 34, 40, 42, 66):
            execute(
                conn,
                "INSERT INTO pay_benefit "
                "(pay_line_id, benefit_type, amount, oi_code, in_box14, pensionable, insurable) "
                "VALUES (?, 'automobile', '10.00', ?, 0, 0, 0)",
                (line_id, code),
            )
        conn.execute("COMMIT")

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert len(return_data.slips) == 2  # primary + Other-Information continuation
    assert return_data.summary.slip_count == 2  # slp_cnt counts physical slips


def test_generate_xml_writes_file(initialized_db: Path, tmp_path: Path) -> None:
    from payette.services.yearend import generate_t4_xml

    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    out = tmp_path / "t4.xml"
    generate_t4_xml(TAX_YEAR, out, maximums=_HIGH_MAX, db_path=initialized_db)
    assert out.exists()
    assert out.read_bytes().startswith(b"<?xml")


# ── T4 slip completeness (boxes 50/52/28/46, RPP/RRSP split) ───────


def test_box20_excludes_group_rrsp(initialized_db: Path) -> None:
    """Box 20 counts only the RPP portion of the registered contribution."""
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [{"rpp": Decimal("100.00"), "group_rrsp": Decimal("40.00")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    # rpp 100 - group RRSP 40 = 60 in box 20 (RC4120 box 20 is RPP only).
    assert slips[0].box_20_rpp == Decimal("60.00")


def test_box26_uses_reduced_pensionable_base(initialized_db: Path) -> None:
    """Box 26 reflects a reduced per-line pensionable base (RC4120 exclusion)."""
    emp = _make_employee("E001", "046454286")
    # Employee turns 18 mid-year: only part of the gross is pensionable. Two lines,
    # the first non-pensionable (base 0), the second fully pensionable.
    _insert_run(
        initialized_db,
        emp,
        [
            {"gross": Decimal("5000.00"), "cpp_pensionable_earnings": Decimal("0")},
            {"gross": Decimal("5000.00"), "cpp_pensionable_earnings": Decimal("5000.00")},
        ],
        pay_date=date(TAX_YEAR, 7, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    slip = slips[0]
    assert slip.box_14_employment_income == Decimal("10000.00")  # box 14 unchanged
    assert slip.box_26_cpp_pensionable == Decimal("5000.00")  # excludes non-pensionable line


def test_cpp_exempt_forces_box26_zero_and_code(initialized_db: Path) -> None:
    """A full-year CPP exemption zeroes box 26 and emits the box-28 code."""
    emp = _make_employee("E001", "046454286", cpp_exempt_reason="other")
    # No CPP withheld (consistent with the exemption), but pensionable earnings exist.
    _insert_run(
        initialized_db,
        emp,
        [{"cpp": Decimal("0"), "net": Decimal("3845.00")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert slips[0].box_26_cpp_pensionable == Decimal("0")

    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert return_data.slips[0].cpp_exempt is True


def test_ei_exempt_forces_box24_zero(initialized_db: Path) -> None:
    """A full-year EI exemption zeroes box 24."""
    emp = _make_employee("E001", "046454286", ei_exempt_reason="controlling_shareholder")
    _insert_run(
        initialized_db,
        emp,
        [{"ei": Decimal("0"), "net": Decimal("3925.00")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert slips[0].box_24_ei_insurable == Decimal("0")


def test_cpp_exempt_with_contributions_refuses_to_file(initialized_db: Path) -> None:
    """A3 guard: box-28 CPP exemption contradicting box-16 CPP refuses to file."""
    emp = _make_employee("E001", "046454286", cpp_exempt_reason="other")
    # CPP was withheld — inconsistent with a full-year exemption (RC4120 box 28).
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    with pytest.raises(T4ExemptionInconsistencyError, match="CPP"):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_cpt30_midyear_leaves_box28_blank_and_files(initialized_db: Path) -> None:
    """A mid-year CPT30 stop has box 16 > 0, so box 28 stays blank and the
    slip files without tripping the exemption-inconsistency guard (unreachable for a
    correctly-wired exemption)."""
    emp = _make_employee(
        "E001",
        "046454286",
        cpp_exempt_reason="cpt30_election",
        cpt30_effective_date=date(TAX_YEAR, 6, 1),
    )
    # The employee contributed CPP for the months before the election (box 16 > 0).
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    # No T4ExemptionInconsistencyError: box 28 is not set for a mid-year stop.
    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert return_data.slips[0].cpp_exempt is False
    assert return_data.slips[0].box_16_employee_cpp > 0


def test_box46_charitable_donations_aggregate(initialized_db: Path) -> None:
    """Payroll-deducted charitable donations aggregate to box 46."""
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [
            {"charitable_donations": Decimal("25.00"), "net": Decimal("3520.00")},
            {"charitable_donations": Decimal("25.00"), "net": Decimal("3520.00")},
        ],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert slips[0].box_46_charitable_donations == Decimal("50.00")


def test_box50_guard_when_rpp_present_without_registration(initialized_db: Path) -> None:
    """Box 20 > 0 with no box-50 registration number refuses to file."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))  # rpp 50 default
    employer = _employer_with_filing_info().model_copy(
        update={"rpp_dpsp_registration_number": None}
    )
    save_employer(employer, db_path=initialized_db)
    with pytest.raises(MissingT4FilingInfoError, match=r"box 50|registration"):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_box50_emitted_when_registration_set(initialized_db: Path) -> None:
    """The box-50 number is emitted on a slip that reports RPP contributions."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)  # reg = 1234567
    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert return_data.slips[0].rpp_dpsp_registration_number == "1234567"


def test_pension_adjustment_set_and_preserved(initialized_db: Path) -> None:
    """Box 52 is operator-set, totals into the summary, and survives recompute."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    slips, summary = refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_pension_adjustment(TAX_YEAR, emp, "ON", Decimal("2400"), db_path=initialized_db)

    # Recompute must NOT clobber the operator-entered PA.
    slips, summary = refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert slips[0].box_52_pension_adjustment == Decimal("2400")
    assert summary.total_pension_adjustment == Decimal("2400")


def test_pension_adjustment_rejects_cents(initialized_db: Path) -> None:
    """Box 52 is reported in whole dollars only (RC4120)."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    with pytest.raises(ValueError, match="whole dollars"):
        set_pension_adjustment(TAX_YEAR, emp, "ON", Decimal("2400.50"), db_path=initialized_db)


def test_new_boxes_validate_against_cra_xsd(initialized_db: Path) -> None:
    """Acceptance gate: boxes 46/50/52 + box-28 codes stay schema-valid."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")

    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [{"charitable_donations": Decimal("25.00"), "net": Decimal("3520.00")}],
        pay_date=date(TAX_YEAR, 6, 30),
    )
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_pension_adjustment(TAX_YEAR, emp, "ON", Decimal("2400"), db_path=initialized_db)

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)  # the gate
    assert b"<chrty_dons_amt>25.00</chrty_dons_amt>" in xml_bytes
    assert b"<padj_amt>2400.00</padj_amt>" in xml_bytes
    assert b"<rpp_dpsp_rgst_nbr>1234567</rpp_dpsp_rgst_nbr>" in xml_bytes
    assert b"<tot_padj_amt>2400.00</tot_padj_amt>" in xml_bytes


# ── Per-province T4 slips ─────────────────────────────────


def test_separate_slip_per_province(initialized_db: Path) -> None:
    """An employee working in >1 province gets one slip per province (RC4120)."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))  # ON (default)
    _insert_run(
        initialized_db,
        emp,
        [{"province_of_employment": "BC"}],
        pay_date=date(TAX_YEAR, 7, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert len(slips) == 2
    assert {s.province_of_employment for s in slips} == {"BC", "ON"}
    # Split slips reconcile to the employee's YTD (box 14 = 5000 + 5000).
    assert sum((s.box_14_employment_income for s in slips), Decimal("0")) == Decimal("10000.00")
    # Each province slip carries only its own line.
    by_prov = {s.province_of_employment: s for s in slips}
    assert by_prov["ON"].box_14_employment_income == Decimal("5000.00")
    assert by_prov["BC"].box_14_employment_income == Decimal("5000.00")


def test_refresh_persists_per_province_slips(initialized_db: Path) -> None:
    """Refresh stores two slips and the summary counts them per slip."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    _insert_run(
        initialized_db, emp, [{"province_of_employment": "BC"}], pay_date=date(TAX_YEAR, 7, 31)
    )
    slips, summary = refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert len(slips) == 2
    assert summary.slip_count == 2
    # Totals across both slips still reconcile.
    assert summary.total_employment_income == Decimal("10000.00")


def test_pension_adjustment_is_per_province_slip(initialized_db: Path) -> None:
    """Box 52 is set on one province slip without touching the other."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))  # ON
    _insert_run(
        initialized_db, emp, [{"province_of_employment": "BC"}], pay_date=date(TAX_YEAR, 7, 31)
    )
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_pension_adjustment(TAX_YEAR, emp, "ON", Decimal("1200"), db_path=initialized_db)

    by_prov = {s.province_of_employment: s for s in list_t4_slips(TAX_YEAR, db_path=initialized_db)}
    assert by_prov["ON"].box_52_pension_adjustment == Decimal("1200")
    assert by_prov["BC"].box_52_pension_adjustment == Decimal("0")


def test_multi_province_slips_validate_against_cra_xsd(initialized_db: Path) -> None:
    """Acceptance gate: two slips for one employee stay schema-valid."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")

    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))  # ON
    _insert_run(
        initialized_db, emp, [{"province_of_employment": "BC"}], pay_date=date(TAX_YEAR, 6, 30)
    )
    save_employer(_employer_with_filing_info(), db_path=initialized_db)

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert len(return_data.slips) == 2
    assert {s.province_of_employment for s in return_data.slips} == {"BC", "ON"}
    xml_bytes = t4_xml_string(return_data)
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)  # the gate
    assert b"<slp_cnt>2</slp_cnt>" in xml_bytes
    assert b"<empt_prov_cd>BC</empt_prov_cd>" in xml_bytes
    assert b"<empt_prov_cd>ON</empt_prov_cd>" in xml_bytes


# ── Employment codes (box 29) & self-employed fishers ──────────


def test_empt_cd_emitted_for_employment_code(initialized_db: Path) -> None:
    """A non-blank-box-14 employment code (15) emits empt_cd; box 14 kept."""
    emp = _make_employee("E001", "046454286", employment_code=15)
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert return_data.slips[0].employment_code == 15
    xml_bytes = t4_xml_string(return_data)
    assert b"<empt_cd>15</empt_cd>" in xml_bytes
    # Code 15 does not blank box 14 — the income is still reported.
    assert return_data.slips[0].box_14_employment_income > 0


def test_no_empt_cd_for_standard_employment(initialized_db: Path) -> None:
    """A standard employee (no code) omits empt_cd entirely."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)

    from payette.output.t4_xml import t4_xml_string

    xml_bytes = t4_xml_string(assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db))
    assert b"<empt_cd>" not in xml_bytes


def test_box14_suppressed_for_blank_box14_code(initialized_db: Path) -> None:
    """Codes 11/12/13/17 blank box 14 but still feed boxes 24/26."""
    emp = _make_employee("E001", "046454286", employment_code=13)  # barber/hairdresser
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    slip = slips[0]
    assert slip.box_14_employment_income == Decimal("0")  # suppressed
    # The remuneration still feeds the EI-insurable and CPP-pensionable bases.
    assert slip.box_24_ei_insurable == Decimal("5000.00")
    assert slip.box_26_cpp_pensionable == Decimal("5000.00")


def test_blank_box14_code_with_box14_benefit_refuses(initialized_db: Path) -> None:
    """Guard: a box-14 benefit on a blank-box-14-code slip refuses to file."""
    from payette.services.yearend import T4EmploymentCodeInconsistencyError

    emp = _make_employee("E001", "046454286", employment_code=13)
    # A taxable benefit that reports in box 14 (code 34 automobile) contradicts the
    # box-14-blank rule for code 13.
    with connect(initialized_db) as conn:
        conn.execute("BEGIN")
        run = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
            "VALUES (?, ?, ?, 12, 'native', 'finalized', ?)",
            (
                date(TAX_YEAR, 1, 31).isoformat(),
                date(TAX_YEAR, 1, 31).isoformat(),
                date(TAX_YEAR, 1, 31).isoformat(),
                datetime.now(UTC).isoformat(),
            ),
        )
        line = execute(
            conn,
            "INSERT INTO pay_line "
            "(pay_run_id, employee_id, origin, gross, bonus, federal_tax, provincial_tax, "
            " cpp, cpp2, ei, net, employer_cpp, employer_cpp2, employer_ei, "
            " td1_federal_claim_code, td1_provincial_claim_code, province_of_employment) "
            "VALUES (?, ?, 'native', '5000.00', '0', '700.00', '300.00', '300.00', '0', "
            " '80.00', '3620.00', '300.00', '0', '112.00', 1, 1, 'ON')",
            (run.lastrowid, emp),
        )
        execute(
            conn,
            "INSERT INTO pay_benefit (pay_line_id, benefit_type, amount, oi_code, "
            "in_box14, pensionable, insurable) VALUES (?, 'automobile', '600.00', 34, 1, 1, 0)",
            (line.lastrowid,),
        )
        conn.execute("COMMIT")
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    with pytest.raises(T4EmploymentCodeInconsistencyError, match="box 14"):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_fisher_other_information_78_79_derives_box24(initialized_db: Path) -> None:
    """Fisher: code 78 gross + code 79 (=box 24) emitted; box 14 blank."""
    from payette.services.yearend import set_fisher_amounts

    emp = _make_employee("E001", "046454286", employment_code=17)
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_fisher_amounts(
        TAX_YEAR,
        emp,
        "ON",
        gross_income=Decimal("42000.00"),
        fisher_type=1,
        db_path=initialized_db,
    )

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    slip = return_data.slips[0]
    # box 14 blank (code 17); box 24 carries the insurable earnings.
    assert slip.box_14_employment_income == Decimal("0")
    codes = {oi.code: oi.amount for oi in slip.other_information}
    assert codes[78] == Decimal("42000.00")  # gross income
    # Code 79 (net partnership) reports the same amount as box 24 — reconciliation.
    assert codes[79] == slip.box_24_ei_insurable
    xml_bytes = t4_xml_string(return_data)
    assert b"<fish_gro_ern_amt>42000.00</fish_gro_ern_amt>" in xml_bytes
    assert b"<fish_net_ptnr_amt>" in xml_bytes


def test_fisher_type2_emits_code80(initialized_db: Path) -> None:
    """Fisher: type 2 (shareperson) emits code 80 = box 24."""
    from payette.services.yearend import set_fisher_amounts

    emp = _make_employee("E001", "046454286", employment_code=17)
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_fisher_amounts(
        TAX_YEAR, emp, "ON", gross_income=Decimal("30000.00"), fisher_type=2, db_path=initialized_db
    )
    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    codes = {oi.code: oi.amount for oi in return_data.slips[0].other_information}
    assert 79 not in codes
    assert codes[80] == return_data.slips[0].box_24_ei_insurable


def test_fisher_code17_without_gross_refuses(initialized_db: Path) -> None:
    """Fisher guard: code 17 with no fisher gross income refuses to file."""
    from payette.services.yearend import T4FisherInfoError

    emp = _make_employee("E001", "046454286", employment_code=17)
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    with pytest.raises(T4FisherInfoError, match="fisher gross income"):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_fisher_amounts_without_code17_refuses(initialized_db: Path) -> None:
    """Fisher guard: fisher amounts on a non-fisher slip refuse to file."""
    from payette.services.yearend import T4FisherInfoError, set_fisher_amounts

    emp = _make_employee("E001", "046454286")  # no employment code
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_fisher_amounts(
        TAX_YEAR, emp, "ON", gross_income=Decimal("1000.00"), fisher_type=1, db_path=initialized_db
    )
    with pytest.raises(T4FisherInfoError, match="not"):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_set_fisher_amounts_requires_both_or_neither(initialized_db: Path) -> None:
    """set_fisher_amounts rejects a gross without a type (and vice versa)."""
    from payette.services.yearend import set_fisher_amounts

    emp = _make_employee("E001", "046454286", employment_code=17)
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    with pytest.raises(ValueError, match="together"):
        set_fisher_amounts(
            TAX_YEAR,
            emp,
            "ON",
            gross_income=Decimal("100.00"),
            fisher_type=None,
            db_path=initialized_db,
        )


def test_fisher_amounts_preserved_across_recompute(initialized_db: Path) -> None:
    """Fisher: stored gross/type survive a year-end recompute (like box 52)."""
    from payette.services.yearend import set_fisher_amounts

    emp = _make_employee("E001", "046454286", employment_code=17)
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_fisher_amounts(
        TAX_YEAR, emp, "ON", gross_income=Decimal("42000.00"), fisher_type=1, db_path=initialized_db
    )
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    slip = list_t4_slips(TAX_YEAR, db_path=initialized_db)[0]
    assert slip.fisher_gross_income == Decimal("42000.00")
    assert slip.fisher_type == 1


def test_employment_code_and_fisher_validate_against_cra_xsd(initialized_db: Path) -> None:
    """Acceptance gate: empt_cd + fisher Other Information stay schema-valid."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")

    from payette.output.t4_xml import t4_xml_string
    from payette.services.yearend import set_fisher_amounts

    fisher = _make_employee("E001", "046454286", last="Fisher", employment_code=17)
    seasonal = _make_employee("E002", "193456787", last="Seasonal", employment_code=15)
    _insert_multi_run(
        initialized_db, [(fisher, {}), (seasonal, {})], pay_date=date(TAX_YEAR, 6, 30)
    )
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    set_fisher_amounts(
        TAX_YEAR,
        fisher,
        "ON",
        gross_income=Decimal("55000.00"),
        fisher_type=2,
        db_path=initialized_db,
    )

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)  # the gate
    assert b"<empt_cd>17</empt_cd>" in xml_bytes
    assert b"<empt_cd>15</empt_cd>" in xml_bytes
    assert b"<fish_gro_ern_amt>55000.00</fish_gro_ern_amt>" in xml_bytes
    assert b"<fish_shr_prsn_amt>" in xml_bytes


# ── Quebec T4 boxes 17 / 17A / 55 / 56 ───────────────────────

# For a QC line, the pay-line ``cpp``/``cpp2`` carry the QPP/QPP2 amounts (mapped
# through the engine boundary) and ``qpip`` the QPIP premium (box 55).


def test_qc_slip_reports_qpp_qpip_not_cpp(initialized_db: Path) -> None:
    """A QC slip reports QPP (17/17A) and QPIP (55/56); box 16/16A are zero."""
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [
            {
                "province_of_employment": "QC",
                "cpp": Decimal("300.00"),  # QPP for a QC line
                "cpp2": Decimal("15.00"),  # QPP2
                "qpip": Decimal("22.00"),  # box 55
            }
        ],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert len(slips) == 1
    slip = slips[0]
    assert slip.province_of_employment == "QC"
    # CPP (16/16A) blank; QPP (17/17A) carries the amounts — mutually exclusive.
    assert slip.box_16_employee_cpp == Decimal("0")
    assert slip.box_16a_employee_cpp2 == Decimal("0")
    assert slip.box_17_employee_qpp == Decimal("300.00")
    assert slip.box_17a_employee_qpp2 == Decimal("15.00")
    # QPIP: box 55 the premium, box 56 the insurable base (gross + bonus = 5000).
    assert slip.box_55_qpip_premiums == Decimal("22.00")
    assert slip.box_56_qpip_insurable == Decimal("5000.00")
    # EI is still reported for a QC employee (box 18) and rolls into the summary.
    assert slip.box_18_employee_ei == Decimal("80.00")
    # Box 26 (shared CPP/QPP pensionable) is populated as usual.
    assert slip.box_26_cpp_pensionable == Decimal("5000.00")


def test_qc_boxes_absent_from_summary(initialized_db: Path) -> None:
    """QPP/QPIP are Revenu Quebec figures; the T4 Summary CPP total excludes QPP."""
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [{"province_of_employment": "QC", "cpp": Decimal("300.00"), "qpip": Decimal("22.00")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    _slips, summary = refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    # box 16 total is 0 (the QPP sits in box 17, which the summary does not carry).
    assert summary.total_employee_cpp == Decimal("0")
    assert summary.total_employee_cpp2 == Decimal("0")
    # EI does roll into the summary normally.
    assert summary.total_employee_ei == Decimal("80.00")


def test_non_qc_slip_has_zero_qpp_qpip(initialized_db: Path) -> None:
    """A non-QC slip reports CPP (16/16A) and zero QPP/QPIP (17/17A/55/56)."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))  # ON
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    slip = slips[0]
    assert slip.box_16_employee_cpp == Decimal("300.00")
    assert slip.box_17_employee_qpp == Decimal("0")
    assert slip.box_17a_employee_qpp2 == Decimal("0")
    assert slip.box_55_qpip_premiums == Decimal("0")
    assert slip.box_56_qpip_insurable == Decimal("0")


def test_qc_box_56_caps_at_qpip_maximum(initialized_db: Path) -> None:
    """Box 56 (QPIP insurable) caps at the year's QPIP maximum insurable earnings."""
    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [
            {
                "province_of_employment": "QC",
                "gross": Decimal("120000.00"),
                "net": Decimal("118545.00"),
                "cpp": Decimal("300.00"),
                "qpip": Decimal("500.00"),
            }
        ],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    capped = AnnualMaximums(
        ympe=Decimal("74600.00"),
        cpp_basic_exemption=Decimal("3500.00"),
        yampe=Decimal("85000.00"),
        ei_max_insurable=Decimal("65700.00"),
        qpip_max_insurable=Decimal("98000.00"),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, capped, db_path=initialized_db)
    assert slips[0].box_56_qpip_insurable == Decimal("98000.00")  # capped


def test_cpp_qpp_mutual_exclusivity_guard_fires(initialized_db: Path) -> None:
    """The filing guard refuses a slip that reports both box 16 (CPP) and 17 (QPP)."""
    emp = _make_employee("E001", "046454286")
    employee = get_employee(emp, db_path=initialized_db)
    assert employee is not None
    slip = T4Slip(
        tax_year=TAX_YEAR,
        employee_id=emp,
        province_of_employment="QC",
        box_16_employee_cpp=Decimal("300.00"),
        box_17_employee_qpp=Decimal("300.00"),
    )
    with pytest.raises(T4QuebecInconsistencyError):
        _guard_quebec_boxes(employee, slip)


def test_qpip_without_qc_guard_fires(initialized_db: Path) -> None:
    """The filing guard refuses QPIP (box 55/56) on a non-Quebec slip."""
    emp = _make_employee("E001", "046454286")
    employee = get_employee(emp, db_path=initialized_db)
    assert employee is not None
    slip = T4Slip(
        tax_year=TAX_YEAR,
        employee_id=emp,
        province_of_employment="ON",
        box_16_employee_cpp=Decimal("300.00"),
        box_55_qpip_premiums=Decimal("22.00"),
    )
    with pytest.raises(T4QuebecInconsistencyError):
        _guard_quebec_boxes(employee, slip)


def test_qc_and_non_qc_split_reconciles_to_ytd(initialized_db: Path) -> None:
    """An employee with a QC and a non-QC slip: each carries its own QPP/CPP."""
    emp = _make_employee("E001", "046454286")
    _insert_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))  # ON
    _insert_run(
        initialized_db,
        emp,
        [{"province_of_employment": "QC", "cpp": Decimal("250.00"), "qpip": Decimal("18.00")}],
        pay_date=date(TAX_YEAR, 7, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert len(slips) == 2
    by_prov = {s.province_of_employment: s for s in slips}
    # ON slip: CPP in box 16, no QPP/QPIP.
    assert by_prov["ON"].box_16_employee_cpp == Decimal("300.00")
    assert by_prov["ON"].box_17_employee_qpp == Decimal("0")
    assert by_prov["ON"].box_55_qpip_premiums == Decimal("0")
    # QC slip: QPP in box 17, QPIP in box 55, no CPP.
    assert by_prov["QC"].box_16_employee_cpp == Decimal("0")
    assert by_prov["QC"].box_17_employee_qpp == Decimal("250.00")
    assert by_prov["QC"].box_55_qpip_premiums == Decimal("18.00")
    # Box 14 across both slips still reconciles to YTD (5000 + 5000).
    assert sum((s.box_14_employment_income for s in slips), Decimal("0")) == Decimal("10000.00")


def test_qc_slip_validates_against_cra_xsd(initialized_db: Path) -> None:
    """Acceptance gate: a QC slip's QPP/QPIP XML stays schema-valid."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")

    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [
            {
                "province_of_employment": "QC",
                "cpp": Decimal("300.00"),
                "cpp2": Decimal("15.00"),
                "qpip": Decimal("22.00"),
            }
        ],
        pay_date=date(TAX_YEAR, 6, 30),
    )
    save_employer(_employer_with_filing_info(), db_path=initialized_db)

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)  # the gate

    assert b"<qpp_cntrb_amt>300.00</qpp_cntrb_amt>" in xml_bytes
    assert b"<qppe_cntrb_amt>15.00</qppe_cntrb_amt>" in xml_bytes
    assert b"<prov_pip_amt>22.00</prov_pip_amt>" in xml_bytes
    assert b"<prov_insu_ern_amt>5000.00</prov_insu_ern_amt>" in xml_bytes
    assert b"<empt_prov_cd>QC</empt_prov_cd>" in xml_bytes
    # CPP boxes are absent on a QC slip (mutually exclusive with QPP).
    assert b"<cpp_cntrb_amt>" not in xml_bytes


QPIP_MAX_INSURABLE_2026 = Decimal("103000.00")


def test_qc_slip_box_56_at_six_digit_qpip_maximum_validates_against_cra_xsd(
    initialized_db: Path,
) -> None:
    """Acceptance gate: box 56 at a QPIP maximum of $100,000 or more stays schema-valid."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")

    emp = _make_employee("E001", "046454286")
    _insert_run(
        initialized_db,
        emp,
        [
            {
                "province_of_employment": "QC",
                "gross": Decimal("120000.00"),
                "qpip": Decimal("442.90"),
            }
        ],
        pay_date=date(TAX_YEAR, 6, 30),
    )
    save_employer(_employer_with_filing_info(), db_path=initialized_db)
    maximums = AnnualMaximums(
        ympe=Decimal("74600.00"),
        cpp_basic_exemption=Decimal("3500.00"),
        yampe=Decimal("85000.00"),
        ei_max_insurable=Decimal("65700.00"),
        qpip_max_insurable=QPIP_MAX_INSURABLE_2026,
    )

    from payette.output.t4_xml import t4_xml_string

    return_data = assemble_t4_xml(TAX_YEAR, maximums=maximums, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)

    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)  # the gate
    assert b"<prov_insu_ern_amt>103000.00</prov_insu_ern_amt>" in xml_bytes


PSW_INCOME = Decimal("1200.00")


def _seed_psw_slip(db: Path) -> int:
    emp = _make_employee("E001", "046454286")
    _insert_run(db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    save_employer(_employer_with_filing_info(), db_path=db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=db)
    return emp


def test_psw_income_code_96_validates_preserves_and_emits(initialized_db: Path) -> None:
    """Code 96 is bounded by box 14, survives recompute, and emits schema-valid XML."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")
    from payette.output.t4_xml import t4_xml_string

    emp = _seed_psw_slip(initialized_db)
    box_14 = list_t4_slips(TAX_YEAR, db_path=initialized_db)[0].box_14_employment_income

    with pytest.raises(ValueError, match="cannot exceed box 14"):
        set_eligible_psw_income(
            TAX_YEAR, emp, "ON", box_14 + Decimal("0.01"), db_path=initialized_db
        )
    with pytest.raises(ValueError, match="negative"):
        set_eligible_psw_income(TAX_YEAR, emp, "ON", Decimal("-1"), db_path=initialized_db)

    set_eligible_psw_income(TAX_YEAR, emp, "ON", PSW_INCOME, db_path=initialized_db)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert list_t4_slips(TAX_YEAR, db_path=initialized_db)[0].eligible_psw_income == PSW_INCOME

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)
    assert b"<elg_prsnl_spprt_wrkr_inc_amt>1200.00</elg_prsnl_spprt_wrkr_inc_amt>" in xml_bytes


def test_psw_income_with_six_other_codes_spills_to_continuation_slip(
    initialized_db: Path,
) -> None:
    """Code 96 counts toward the six-code limit: six benefits plus code 96 is two slips."""
    emp = _seed_psw_slip(initialized_db)
    set_eligible_psw_income(TAX_YEAR, emp, "ON", PSW_INCOME, db_path=initialized_db)
    with connect(initialized_db) as conn:
        line_id = conn.execute("SELECT id FROM pay_line").fetchone()[0]
        conn.execute("BEGIN")
        for code in (30, 31, 32, 34, 40, 42):
            execute(
                conn,
                "INSERT INTO pay_benefit "
                "(pay_line_id, benefit_type, amount, oi_code, in_box14, pensionable, insurable) "
                "VALUES (?, 'automobile', '10.00', ?, 0, 0, 0)",
                (line_id, code),
            )
        conn.execute("COMMIT")

    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)

    assert len(return_data.slips) == 2
    assert [info.code for info in return_data.slips[1].other_information] == [96]


def test_psw_income_above_shrunken_box_14_refuses_assembly(initialized_db: Path) -> None:
    """A stored code 96 that now exceeds box 14 is refused, never emitted."""
    from payette.services.yearend import T4PswIncomeError

    _seed_psw_slip(initialized_db)
    with connect(initialized_db) as conn:
        execute(conn, "UPDATE t4_slip SET eligible_psw_income = '999999.00'", [])

    with pytest.raises(T4PswIncomeError):
        assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
