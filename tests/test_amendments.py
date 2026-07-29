"""Tests for amended / cancelled T4 returns (RC4120).

Covers, against the isolated migrated test database and the vendored CRA XSD:

* the per-slip ``rpt_tcd`` (O/A/C) and summary ``rpt_tcd`` (O/A — no C) plus the
  ``fileramendmentnote`` serialize correctly;
* the mixed-submission guard (a file must not mix original with amended/cancelled
  slips) enforced by the :class:`~payette.output.t4_xml.T4XmlReturn` validator;
* ``set_report_type`` persistence and its survival across a year-end recompute;
* the amendment-only assembly (only A/C slips, amended summary, joined note, totals
  reconciled to the included slips) and its CRA-XSD acceptance gate for both an
  amended and a cancelled submission;
* the original annual return staying all-``O`` even when a slip is marked A/C.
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
from payette.output.t4_xml import (
    T4XmlError,
    T4XmlReturn,
    T4XmlSlip,
    T4XmlSummary,
    T4XmlTransmitter,
    t4_xml_string,
)
from payette.services import (
    create_employee,
    list_t4_slips,
    save_employer,
)
from payette.services.payruns import insert_pay_line
from payette.services.yearend import (
    NoAmendedSlipsError,
    assemble_t4_amendment_xml,
    assemble_t4_xml,
    refresh_t4_slips,
    set_report_type,
)

TAX_YEAR = 2025

_HIGH_MAX = AnnualMaximums(
    ympe=Decimal("1000000.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("1000000.00"),
    ei_max_insurable=Decimal("1000000.00"),
    qpip_max_insurable=Decimal("1000000.00"),
)


# ── Fixtures / helpers ───────────────────────────────────────────────────────


def _employer() -> Employer:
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
        rpp_dpsp_registration_number="1234567",
    )


def _make_employee(db_path: Path, number: str, sin: str, *, last: str = "Doe") -> int:
    employee = create_employee(
        Employee(
            employee_number=number,
            first_name="Jane",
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
            dental_benefit_code=2,
        ),
        db_path=db_path,
    )
    assert employee.id is not None
    return employee.id


def _insert_run(db_path: Path, entries: list[int], *, pay_date: date) -> None:
    """Insert one finalized native run with a standard line per employee id."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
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
        for employee_id in entries:
            insert_pay_line(
                conn,
                PayLine(
                    pay_run_id=run_id,
                    employee_id=employee_id,
                    origin="native",
                    gross=Decimal("5000.00"),
                    federal_tax=Decimal("700.00"),
                    provincial_tax=Decimal("300.00"),
                    cpp=Decimal("300.00"),
                    cpp2=Decimal("0"),
                    ei=Decimal("80.00"),
                    rpp=Decimal("50.00"),
                    union_dues=Decimal("25.00"),
                    net=Decimal("3545.00"),
                    employer_cpp=Decimal("300.00"),
                    employer_ei=Decimal("112.00"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment="ON",
                ),
            )
        conn.execute("COMMIT")


@pytest.fixture
def two_slip_db(initialized_db: Path) -> Path:
    """DB with an employer + two employees, each with a finalized line and a slip."""
    save_employer(_employer(), db_path=initialized_db)
    e1 = _make_employee(initialized_db, "E001", "046454286", last="Alpha")
    e2 = _make_employee(initialized_db, "E002", "193456787", last="Beta")
    _insert_run(initialized_db, [e1, e2], pay_date=date(TAX_YEAR, 6, 30))
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    return initialized_db


def _xml_slip(**over: object) -> T4XmlSlip:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "surname": "Alpha",
        "given_name": "Jane",
        "initial": None,
        "sin": "046454286",
        "employee_number": "E001",
        "province_of_employment": "ON",
        "dental_benefit_code": 2,
        "box_14_employment_income": Decimal("5000.00"),
        "box_24_ei_insurable": Decimal("5000.00"),
        "box_26_cpp_pensionable": Decimal("5000.00"),
    }
    base.update(over)
    return T4XmlSlip(**base)  # type: ignore[arg-type]


def _xml_summary(**over: object) -> T4XmlSummary:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "employer_name_lines": ["Acme Widgets"],
        "contact_name": "Jane Manager",
        "contact_area_code": "613",
        "contact_phone": "555-1234",
        "contact_extension": None,
        "tax_year": TAX_YEAR,
        "slip_count": 1,
    }
    base.update(over)
    return T4XmlSummary(**base)  # type: ignore[arg-type]


def _transmitter() -> T4XmlTransmitter:
    return T4XmlTransmitter(
        account_bn15="123456789RP0001",
        submission_ref="T4A2025",
        summary_count=1,
        language="E",
        name="Acme Widgets",
        country_code="CAN",
        contact_name="Jane Manager",
        contact_area_code="613",
        contact_phone="555-1234",
        contact_extension=None,
        contact_email="payroll@acme.example",
    )


# ── Serialization ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", ["A", "C"])
def test_slip_report_type_serializes(code: str) -> None:
    ret = T4XmlReturn(
        transmitter=_transmitter(),
        slips=[_xml_slip(report_type_code=code)],
        summary=_xml_summary(report_type_code="A"),
    )
    xml = t4_xml_string(ret)
    assert f"<rpt_tcd>{code}</rpt_tcd>".encode() in xml


def test_summary_amended_and_note_serialize() -> None:
    ret = T4XmlReturn(
        transmitter=_transmitter(),
        slips=[_xml_slip(report_type_code="A")],
        summary=_xml_summary(report_type_code="A", amendment_note="Corrected box 14"),
    )
    xml = t4_xml_string(ret)
    assert b"<fileramendmentnote>Corrected box 14</fileramendmentnote>" in xml
    # The summary rpt_tcd is 'A' (amended), even though the slip may be cancelled.
    assert xml.count(b"<rpt_tcd>A</rpt_tcd>") == 2  # slip + summary


def test_blank_amendment_note_is_omitted() -> None:
    summary = _xml_summary(report_type_code="A", amendment_note="   ")
    assert summary.amendment_note is None
    ret = T4XmlReturn(
        transmitter=_transmitter(),
        slips=[_xml_slip(report_type_code="A")],
        summary=summary,
    )
    assert b"fileramendmentnote" not in t4_xml_string(ret)


def test_summary_rejects_cancelled_code() -> None:
    # otherDataType (t4.xsd) has no 'C' — the summary is never cancelled.
    with pytest.raises(ValueError, match="'O' or 'A'"):
        _xml_summary(report_type_code="C")


def test_slip_rejects_unknown_code() -> None:
    with pytest.raises(ValueError, match="'O', 'A', or 'C'"):
        _xml_slip(report_type_code="X")


def test_amendment_note_length_bound() -> None:
    with pytest.raises(ValueError, match="2000 characters"):
        _xml_summary(report_type_code="A", amendment_note="x" * 2001)


# ── Mixed-submission guard (RC4120) ──────────────────────────────────────────


def test_mixed_submission_rejected() -> None:
    with pytest.raises(T4XmlError, match="must not mix"):
        T4XmlReturn(
            transmitter=_transmitter(),
            slips=[_xml_slip(report_type_code="O"), _xml_slip(report_type_code="A")],
            summary=_xml_summary(report_type_code="A"),
        )


def test_amended_slips_need_amended_summary() -> None:
    with pytest.raises(T4XmlError, match="needs an amended"):
        T4XmlReturn(
            transmitter=_transmitter(),
            slips=[_xml_slip(report_type_code="A")],
            summary=_xml_summary(report_type_code="O"),
        )


def test_amended_summary_needs_amended_slip() -> None:
    with pytest.raises(T4XmlError, match="at least one amended"):
        T4XmlReturn(
            transmitter=_transmitter(),
            slips=[_xml_slip(report_type_code="O")],
            summary=_xml_summary(report_type_code="A"),
        )


# ── Persistence ──────────────────────────────────────────────────────────────


def test_set_report_type_persists_and_survives_recompute(two_slip_db: Path) -> None:
    slips = list_t4_slips(TAX_YEAR, db_path=two_slip_db)
    target = slips[0]
    set_report_type(
        TAX_YEAR,
        target.employee_id,
        target.province_of_employment,
        "A",
        amendment_note="Fixed CPP",
        db_path=two_slip_db,
    )
    # A recompute must not clobber the mark (like box 52 / fisher fields).
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=two_slip_db)
    reloaded = {s.employee_id: s for s in list_t4_slips(TAX_YEAR, db_path=two_slip_db)}
    assert reloaded[target.employee_id].report_type_code == "A"
    assert reloaded[target.employee_id].amendment_note == "Fixed CPP"
    # The untouched slip stays original.
    other = next(s for s in slips if s.employee_id != target.employee_id)
    assert reloaded[other.employee_id].report_type_code == "O"


def test_set_report_type_original_clears_note(two_slip_db: Path) -> None:
    slip = list_t4_slips(TAX_YEAR, db_path=two_slip_db)[0]
    set_report_type(
        TAX_YEAR,
        slip.employee_id,
        slip.province_of_employment,
        "A",
        amendment_note="temp",
        db_path=two_slip_db,
    )
    set_report_type(
        TAX_YEAR,
        slip.employee_id,
        slip.province_of_employment,
        "O",
        amendment_note="ignored",
        db_path=two_slip_db,
    )
    reloaded = next(
        s for s in list_t4_slips(TAX_YEAR, db_path=two_slip_db) if s.employee_id == slip.employee_id
    )
    assert reloaded.report_type_code == "O"
    assert reloaded.amendment_note is None


def test_set_report_type_rejects_bad_code(two_slip_db: Path) -> None:
    slip = list_t4_slips(TAX_YEAR, db_path=two_slip_db)[0]
    with pytest.raises(ValueError, match="Report type code"):
        set_report_type(
            TAX_YEAR, slip.employee_id, slip.province_of_employment, "Z", db_path=two_slip_db
        )


# ── Amendment-only assembly ──────────────────────────────────────────────────


def test_assemble_amendment_includes_only_marked_slips(two_slip_db: Path) -> None:
    slips = list_t4_slips(TAX_YEAR, db_path=two_slip_db)
    marked = slips[0]
    set_report_type(
        TAX_YEAR,
        marked.employee_id,
        marked.province_of_employment,
        "A",
        amendment_note="Corrected income tax",
        db_path=two_slip_db,
    )
    ret = assemble_t4_amendment_xml(TAX_YEAR, db_path=two_slip_db)
    assert len(ret.slips) == 1
    assert ret.slips[0].report_type_code == "A"
    assert ret.summary.report_type_code == "A"
    assert ret.summary.slip_count == 1
    assert ret.summary.amendment_note == "Corrected income tax"
    # Totals reconcile to the single included slip (self-consistent file).
    assert ret.summary.total_employment_income == ret.slips[0].box_14_employment_income
    assert ret.summary.employer_cpp == Decimal("300.00")


def test_assemble_amendment_no_marks_raises(two_slip_db: Path) -> None:
    with pytest.raises(NoAmendedSlipsError):
        assemble_t4_amendment_xml(TAX_YEAR, db_path=two_slip_db)


def test_amendment_notes_joined(two_slip_db: Path) -> None:
    e1, e2 = list_t4_slips(TAX_YEAR, db_path=two_slip_db)
    set_report_type(
        TAX_YEAR,
        e1.employee_id,
        e1.province_of_employment,
        "A",
        amendment_note="note one",
        db_path=two_slip_db,
    )
    set_report_type(
        TAX_YEAR,
        e2.employee_id,
        e2.province_of_employment,
        "C",
        amendment_note="note two",
        db_path=two_slip_db,
    )
    ret = assemble_t4_amendment_xml(TAX_YEAR, db_path=two_slip_db)
    assert ret.summary.amendment_note is not None
    assert "note one" in ret.summary.amendment_note
    assert "note two" in ret.summary.amendment_note
    codes = sorted(s.report_type_code for s in ret.slips)
    assert codes == ["A", "C"]


def test_original_return_ignores_amendment_marks(two_slip_db: Path) -> None:
    """The annual return stays all-'O' even when a slip is marked amended (no mixing)."""
    slip = list_t4_slips(TAX_YEAR, db_path=two_slip_db)[0]
    set_report_type(
        TAX_YEAR, slip.employee_id, slip.province_of_employment, "A", db_path=two_slip_db
    )
    ret = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=two_slip_db)
    assert {s.report_type_code for s in ret.slips} == {"O"}
    assert ret.summary.report_type_code == "O"


# ── CRA XSD acceptance gate ───────────────────────────────────────────────────


def _validate(xml_bytes: bytes) -> None:
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)


def test_amended_submission_validates_against_cra_xsd(two_slip_db: Path) -> None:
    slip = list_t4_slips(TAX_YEAR, db_path=two_slip_db)[0]
    set_report_type(
        TAX_YEAR,
        slip.employee_id,
        slip.province_of_employment,
        "A",
        amendment_note="Corrected box 22 income tax",
        db_path=two_slip_db,
    )
    ret = assemble_t4_amendment_xml(TAX_YEAR, db_path=two_slip_db)
    xml = t4_xml_string(ret)
    _validate(xml)
    assert b"<rpt_tcd>A</rpt_tcd>" in xml
    assert b"<fileramendmentnote>" in xml


def test_cancelled_submission_validates_against_cra_xsd(two_slip_db: Path) -> None:
    slip = list_t4_slips(TAX_YEAR, db_path=two_slip_db)[0]
    set_report_type(
        TAX_YEAR, slip.employee_id, slip.province_of_employment, "C", db_path=two_slip_db
    )
    ret = assemble_t4_amendment_xml(TAX_YEAR, db_path=two_slip_db)
    xml = t4_xml_string(ret)
    _validate(xml)
    # Cancelled slip carries 'C'; the summary is 'A' (amended) — otherDataType has no C.
    assert b"<rpt_tcd>C</rpt_tcd>" in xml
    assert b"<rpt_tcd>A</rpt_tcd>" in xml
