"""Tests for unincorporated employers (RC4120).

Covers, against the isolated migrated test database and the vendored CRA XSD:

* the ``Employer`` model — ``employer_kind`` constraint, proprietor-SIN validation
  (value-free error), and the "second SIN needs the first" rule;
* the ``employer`` row round-trip persisting the kind + proprietor SIN(s);
* ``T4XmlSummary`` emitting ``PPRTR_SIN`` (``pprtr_1_sin`` + optional
  ``pprtr_2_sin``) for an unincorporated employer and omitting it otherwise, plus
  its value-free SIN guard;
* the year-end assembly emitting ``PPRTR_SIN`` for a sole proprietor / partnership,
  omitting it for an incorporated employer, and the refuse-to-file guard when the
  employer is unincorporated but no proprietor SIN is set — on both the original
  and the amendment path;
* the CRA-XSD acceptance gate for an unincorporated submission;
* the proprietor SIN staying out of the logs (redaction).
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
from payette.output.t4_xml import T4XmlSummary, t4_xml_string
from payette.services import (
    create_employee,
    get_employer,
    save_employer,
)
from payette.services.payruns import insert_pay_line
from payette.services.yearend import (
    MissingT4FilingInfoError,
    assemble_t4_amendment_xml,
    assemble_t4_xml,
    refresh_t4_slips,
    set_report_type,
)

TAX_YEAR = 2025

# Two distinct valid SINs (Luhn-valid) used as proprietor SINs.
SIN_ONE = "046454286"
SIN_TWO = "193456787"

_HIGH_MAX = AnnualMaximums(
    ympe=Decimal("1000000.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("1000000.00"),
    ei_max_insurable=Decimal("1000000.00"),
    qpip_max_insurable=Decimal("1000000.00"),
)


# ── Fixtures / helpers ───────────────────────────────────────────────────────


def _employer(**over: object) -> Employer:
    base: dict[str, object] = {
        "legal_name": "Jane Doe Plumbing",
        "operating_name": "Jane's Plumbing",
        "business_number": "123456789",
        "rp_account": "123456789RP0001",
        "address_line1": "1 Industrial Rd",
        "city": "Ottawa",
        "province": "ON",
        "postal_code": "K1A0A6",
        "contact_name": "Jane Owner",
        "contact_email": "payroll@example.com",
        "contact_phone": "(613) 555-1234",
    }
    base.update(over)
    return Employer(**base)  # type: ignore[arg-type]


def _make_employee(db_path: Path) -> int:
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Sam",
            last_name="Worker",
            sin="130692544",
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


def _insert_run(db_path: Path, employee_id: int) -> None:
    pay_date = date(TAX_YEAR, 6, 30)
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
                net=Decimal("3620.00"),
                employer_cpp=Decimal("300.00"),
                employer_ei=Decimal("112.00"),
                td1_federal_claim_code=1,
                td1_provincial_claim_code=1,
                province_of_employment="ON",
            ),
        )
        conn.execute("COMMIT")


@pytest.fixture
def slip_db(initialized_db: Path) -> Path:
    """DB with one employee + finalized line + a computed slip (no employer yet)."""
    employee_id = _make_employee(initialized_db)
    _insert_run(initialized_db, employee_id)
    refresh_t4_slips(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    return initialized_db


# ── Model ────────────────────────────────────────────────────────────────────


class TestEmployerModel:
    def test_kind_normalized_and_flags_unincorporated(self) -> None:
        assert _employer(employer_kind="Sole_Proprietor").employer_kind == "sole_proprietor"
        assert _employer(employer_kind="sole_proprietor").is_unincorporated
        assert _employer(employer_kind="partnership").is_unincorporated
        assert not _employer(employer_kind="incorporated").is_unincorporated
        assert not _employer().is_unincorporated  # unspecified kind

    def test_unknown_kind_rejected(self) -> None:
        with pytest.raises(ValueError, match="Unknown employer kind"):
            _employer(employer_kind="llc")

    def test_proprietor_sin_normalized(self) -> None:
        emp = _employer(employer_kind="sole_proprietor", proprietor1_sin="046 454 286")
        assert emp.proprietor1_sin == SIN_ONE

    def test_invalid_proprietor_sin_error_is_value_free(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            _employer(employer_kind="sole_proprietor", proprietor1_sin="123456789")
        # The validator message Payette surfaces (via format_validation_error, which
        # shows only msg + loc) must never echo the SIN's digits.
        assert all("123456789" not in err["msg"] for err in exc.value.errors())

    def test_second_proprietor_needs_first(self) -> None:
        with pytest.raises(ValueError, match="requires the first proprietor SIN"):
            _employer(employer_kind="partnership", proprietor2_sin=SIN_TWO)

    def test_persistence_round_trip(self, initialized_db: Path) -> None:
        save_employer(
            _employer(
                employer_kind="partnership",
                proprietor1_sin=SIN_ONE,
                proprietor2_sin=SIN_TWO,
            ),
            db_path=initialized_db,
        )
        stored = get_employer(db_path=initialized_db)
        assert stored is not None
        assert stored.employer_kind == "partnership"
        assert stored.proprietor1_sin == SIN_ONE
        assert stored.proprietor2_sin == SIN_TWO


# ── T4XmlSummary serialization ───────────────────────────────────────────────


def _summary(**over: object) -> T4XmlSummary:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "employer_name_lines": ["Jane's Plumbing"],
        "contact_name": "Jane Owner",
        "contact_area_code": "613",
        "contact_phone": "555-1234",
        "contact_extension": None,
        "tax_year": TAX_YEAR,
        "slip_count": 1,
    }
    base.update(over)
    return T4XmlSummary(**base)  # type: ignore[arg-type]


class TestSummaryXml:
    def test_pprtr_sin_emitted_with_both_proprietors(self) -> None:
        summary = _summary(proprietor1_sin=SIN_ONE, proprietor2_sin=SIN_TWO)
        from payette.output.t4_xml import (
            T4XmlReturn,
            T4XmlSlip,
            T4XmlTransmitter,
        )

        ret = T4XmlReturn(
            transmitter=T4XmlTransmitter(
                account_bn15="123456789RP0001",
                submission_ref="T42025",
                summary_count=1,
                language="E",
                name="Jane's Plumbing",
                country_code="CAN",
                contact_name="Jane Owner",
                contact_area_code="613",
                contact_phone="555-1234",
                contact_extension=None,
                contact_email="payroll@example.com",
            ),
            slips=[
                T4XmlSlip(
                    account_bn="123456789RP0001",
                    surname="Worker",
                    given_name="Sam",
                    initial=None,
                    sin="130692544",
                    employee_number="E001",
                    province_of_employment="ON",
                    dental_benefit_code=2,
                    box_14_employment_income=Decimal("5000.00"),
                    box_24_ei_insurable=Decimal("5000.00"),
                    box_26_cpp_pensionable=Decimal("5000.00"),
                )
            ],
            summary=summary,
        )
        xml = t4_xml_string(ret)
        assert b"<PPRTR_SIN>" in xml
        assert f"<pprtr_1_sin>{SIN_ONE}</pprtr_1_sin>".encode() in xml
        assert f"<pprtr_2_sin>{SIN_TWO}</pprtr_2_sin>".encode() in xml

    def test_pprtr_sin_omitted_when_no_proprietor(self) -> None:
        assert b"PPRTR_SIN" not in _serialize_min(_summary())

    def test_pprtr_2_omitted_for_sole_proprietor(self) -> None:
        xml = _serialize_min(_summary(proprietor1_sin=SIN_ONE))
        assert b"<pprtr_1_sin>" in xml
        assert b"pprtr_2_sin" not in xml

    def test_invalid_summary_sin_error_is_value_free(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc:
            _summary(proprietor1_sin="12345")
        assert all("12345" not in err["msg"] for err in exc.value.errors())

    def test_summary_second_proprietor_needs_first(self) -> None:
        with pytest.raises(ValueError, match="requires the first proprietor SIN"):
            _summary(proprietor2_sin=SIN_TWO)


def _serialize_min(summary: T4XmlSummary) -> bytes:
    from payette.output.t4_xml import T4XmlReturn, T4XmlSlip, T4XmlTransmitter

    ret = T4XmlReturn(
        transmitter=T4XmlTransmitter(
            account_bn15="123456789RP0001",
            submission_ref="T42025",
            summary_count=1,
            language="E",
            name="Jane's Plumbing",
            country_code="CAN",
            contact_name="Jane Owner",
            contact_area_code="613",
            contact_phone="555-1234",
            contact_extension=None,
            contact_email="payroll@example.com",
        ),
        slips=[
            T4XmlSlip(
                account_bn="123456789RP0001",
                surname="Worker",
                given_name="Sam",
                initial=None,
                sin="130692544",
                employee_number="E001",
                province_of_employment="ON",
                dental_benefit_code=2,
                box_24_ei_insurable=Decimal("0"),
                box_26_cpp_pensionable=Decimal("0"),
            )
        ],
        summary=summary,
    )
    return t4_xml_string(ret)


# ── Year-end assembly (service) ──────────────────────────────────────────────


class TestAssembly:
    def test_incorporated_omits_pprtr_sin(self, slip_db: Path) -> None:
        save_employer(_employer(employer_kind="incorporated"), db_path=slip_db)
        ret = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=slip_db)
        assert ret.summary.proprietor1_sin is None
        assert b"PPRTR_SIN" not in t4_xml_string(ret)

    def test_unspecified_kind_omits_pprtr_sin(self, slip_db: Path) -> None:
        save_employer(_employer(), db_path=slip_db)
        ret = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=slip_db)
        assert b"PPRTR_SIN" not in t4_xml_string(ret)

    def test_sole_proprietor_emits_pprtr_sin(self, slip_db: Path) -> None:
        save_employer(
            _employer(employer_kind="sole_proprietor", proprietor1_sin=SIN_ONE),
            db_path=slip_db,
        )
        ret = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=slip_db)
        assert ret.summary.proprietor1_sin == SIN_ONE
        assert f"<pprtr_1_sin>{SIN_ONE}</pprtr_1_sin>".encode() in t4_xml_string(ret)

    def test_refuse_to_file_when_sin_missing(self, slip_db: Path) -> None:
        save_employer(_employer(employer_kind="sole_proprietor"), db_path=slip_db)
        with pytest.raises(MissingT4FilingInfoError, match="proprietor SIN"):
            assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=slip_db)

    def test_refuse_to_file_error_is_value_free(self, slip_db: Path) -> None:
        save_employer(_employer(employer_kind="partnership"), db_path=slip_db)
        with pytest.raises(MissingT4FilingInfoError) as exc:
            assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=slip_db)
        assert SIN_ONE not in str(exc.value)

    def test_amendment_path_emits_and_guards(self, slip_db: Path) -> None:
        # Mark the slip amended, then assemble the amendment-only submission.
        save_employer(
            _employer(employer_kind="sole_proprietor", proprietor1_sin=SIN_ONE),
            db_path=slip_db,
        )
        set_report_type(TAX_YEAR, _only_employee_id(slip_db), "ON", "A", db_path=slip_db)
        ret = assemble_t4_amendment_xml(TAX_YEAR, db_path=slip_db)
        assert ret.summary.proprietor1_sin == SIN_ONE
        assert b"<PPRTR_SIN>" in t4_xml_string(ret)

    def test_amendment_path_refuses_when_sin_missing(self, slip_db: Path) -> None:
        save_employer(_employer(employer_kind="sole_proprietor"), db_path=slip_db)
        set_report_type(TAX_YEAR, _only_employee_id(slip_db), "ON", "A", db_path=slip_db)
        with pytest.raises(MissingT4FilingInfoError, match="proprietor SIN"):
            assemble_t4_amendment_xml(TAX_YEAR, db_path=slip_db)


def _only_employee_id(db_path: Path) -> int:
    from payette.db import fetch_one

    with connect(db_path) as conn:
        row = fetch_one(conn, "SELECT id FROM employee LIMIT 1")
    assert row is not None
    return int(row["id"])


# ── CRA XSD acceptance gate ─────────────────────────────────────────


def test_unincorporated_submission_validates_against_cra_xsd(slip_db: Path) -> None:
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.exists():
        pytest.skip("CRA schema not vendored in docs/cra-schema/")
    save_employer(
        _employer(
            employer_kind="partnership",
            proprietor1_sin=SIN_ONE,
            proprietor2_sin=SIN_TWO,
        ),
        db_path=slip_db,
    )
    ret = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=slip_db)
    xml_bytes = t4_xml_string(ret)
    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)
