"""Tests for the year-end T4A service, model, and CRA XML.

Covers, against the isolated migrated test database:

* T4A slip CRUD (operator-entered — a recipient is not a payroll employee);
* the six numbered amount boxes (016/018/020/022/024/048) and their reconciliation
  to the stored slips (the T4A Summary totals);
* the refuse-to-file guards (recipient identity, at-least-one-amount);
* the CRA T4A filing XML — **validated against the vendored CRA XSD** as the
  acceptance gate, skipped only where ``xmlschema`` or the schema files
  are unavailable so the suite still runs elsewhere.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pypdf
import pytest

from payette.models.employer import Employer
from payette.models.t4a import T4ASlip, T4ASummary
from payette.output.t4a import render_t4a_slips, render_t4a_summary
from payette.output.t4a_xml import T4AXmlError, t4a_xml_string
from payette.services import save_employer
from payette.services.yearend import MissingT4FilingInfoError, NoSlipsError
from payette.services.yearend_t4a import (
    T4ANoAmountError,
    assemble_t4a_documents,
    assemble_t4a_xml,
    compute_t4a_summary,
    create_t4a_slip,
    delete_t4a_slip,
    generate_t4a_xml,
    get_t4a_slip,
    list_t4a_slips,
    update_t4a_slip,
)

TAX_YEAR = 2025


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
    )


def _individual(**over: object) -> T4ASlip:
    base: dict[str, object] = {
        "tax_year": TAX_YEAR,
        "recipient_type": "individual",
        "recipient_last_name": "Smith",
        "recipient_first_name": "John",
        "recipient_sin": "046454286",
        "box_048_fees_for_services": Decimal("5000.00"),
        "box_022_income_tax": Decimal("250.00"),
    }
    base.update(over)
    return T4ASlip(**base)  # type: ignore[arg-type]


def _business(**over: object) -> T4ASlip:
    base: dict[str, object] = {
        "tax_year": TAX_YEAR,
        "recipient_type": "business",
        "recipient_business_name": "Contractor Co",
        "recipient_bn": "987654321RC0001",
        "box_020_self_employed_commissions": Decimal("12000.00"),
    }
    base.update(over)
    return T4ASlip(**base)  # type: ignore[arg-type]


# ── Model identity rules ─────────────────────────────────────────────────────


def test_individual_requires_surname_and_sin() -> None:
    with pytest.raises(ValueError, match="surname"):
        _individual(recipient_last_name=None)
    with pytest.raises(ValueError, match="SIN"):
        _individual(recipient_sin=None)


def test_individual_must_not_carry_business_fields() -> None:
    with pytest.raises(ValueError, match="business"):
        _individual(recipient_bn="987654321RC0001")


def test_business_requires_name_and_bn() -> None:
    with pytest.raises(ValueError, match="corporate name"):
        _business(recipient_business_name=None)
    with pytest.raises(ValueError, match="business number"):
        _business(recipient_bn=None)


def test_business_must_not_carry_personal_fields() -> None:
    with pytest.raises(ValueError, match="SIN or personal name"):
        _business(recipient_sin="046454286")


def test_bad_sin_shape_rejected() -> None:
    # The validator's own message is value-free: it names only the shape.
    with pytest.raises(ValueError, match="1-9 numeric digits"):
        _individual(recipient_sin="1234567890")  # 10 digits — too long


# ── CRUD ─────────────────────────────────────────────────────────────────────


def test_crud_round_trip(initialized_db: Path) -> None:
    slip_id = create_t4a_slip(_individual(), db_path=initialized_db)
    fetched = get_t4a_slip(slip_id, db_path=initialized_db)
    assert fetched is not None
    assert fetched.recipient_last_name == "Smith"
    assert fetched.box_048_fees_for_services == Decimal("5000.00")

    update_t4a_slip(
        slip_id,
        _individual(box_048_fees_for_services=Decimal("6000.00")),
        db_path=initialized_db,
    )
    assert get_t4a_slip(slip_id, db_path=initialized_db).box_048_fees_for_services == Decimal(
        "6000.00"
    )

    delete_t4a_slip(slip_id, db_path=initialized_db)
    assert get_t4a_slip(slip_id, db_path=initialized_db) is None


def test_update_missing_slip_raises(initialized_db: Path) -> None:
    with pytest.raises(NoSlipsError):
        update_t4a_slip(999, _individual(), db_path=initialized_db)


def test_list_orders_by_id(initialized_db: Path) -> None:
    create_t4a_slip(_individual(), db_path=initialized_db)
    create_t4a_slip(_business(), db_path=initialized_db)
    slips = list_t4a_slips(TAX_YEAR, db_path=initialized_db)
    assert [s.recipient_type for s in slips] == ["individual", "business"]


# ── Refuse-to-file guards ────────────────────────────────────────────────────


def test_empty_amount_slip_refused_on_create(initialized_db: Path) -> None:
    empty = _individual(box_048_fees_for_services=Decimal("0"), box_022_income_tax=Decimal("0"))
    with pytest.raises(T4ANoAmountError, match="no amount"):
        create_t4a_slip(empty, db_path=initialized_db)


def test_no_employer_profile_refuses_documents(initialized_db: Path) -> None:
    create_t4a_slip(_individual(), db_path=initialized_db)
    from payette.services.yearend import NoEmployerProfileError

    with pytest.raises(NoEmployerProfileError):
        assemble_t4a_documents(TAX_YEAR, db_path=initialized_db)


def test_no_slips_refuses_xml(initialized_db: Path) -> None:
    save_employer(_employer(), db_path=initialized_db)
    with pytest.raises(NoSlipsError):
        assemble_t4a_xml(TAX_YEAR, db_path=initialized_db)


def test_missing_rp_account_refuses_xml(initialized_db: Path) -> None:
    employer = _employer().model_copy(update={"rp_account": None, "business_number": None})
    save_employer(employer, db_path=initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    with pytest.raises(MissingT4FilingInfoError):
        assemble_t4a_xml(TAX_YEAR, db_path=initialized_db)


# ── Reconciliation ───────────────────────────────────────────────────────────


def test_summary_reconciles_to_slips(initialized_db: Path) -> None:
    create_t4a_slip(_individual(), db_path=initialized_db)  # fees 5000, tax 250
    create_t4a_slip(
        _individual(
            recipient_sin="193456787",
            box_048_fees_for_services=Decimal("1500.00"),
            box_022_income_tax=Decimal("0"),
        ),
        db_path=initialized_db,
    )
    create_t4a_slip(_business(), db_path=initialized_db)  # commissions 12000

    summary = compute_t4a_summary(TAX_YEAR, db_path=initialized_db)
    assert summary.slip_count == 3
    assert summary.total_fees_for_services == Decimal("6500.00")
    assert summary.total_self_employed_commissions == Decimal("12000.00")
    assert summary.total_income_tax == Decimal("250.00")


def test_summary_from_slips_is_pure() -> None:
    summary = T4ASummary.from_slips(TAX_YEAR, [_individual(), _business()])
    assert summary.total_fees_for_services == Decimal("5000.00")
    assert summary.total_self_employed_commissions == Decimal("12000.00")


# ── CRA XML acceptance gate ──────────────────────────────────────────────────


def test_xml_validates_against_cra_xsd(initialized_db: Path) -> None:
    """Acceptance gate: generated T4A XML validates against the vendored CRA XSD."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4A.xsd")
    if not schema_path.is_file():
        pytest.skip("CRA T4A schema not vendored in docs/cra-schema/")

    save_employer(_employer(), db_path=initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    create_t4a_slip(_business(), db_path=initialized_db)

    return_data = assemble_t4a_xml(TAX_YEAR, db_path=initialized_db)
    xml_bytes = t4a_xml_string(return_data)

    xmlschema.XMLSchema(str(schema_path)).validate(xml_bytes)  # raises on violation — the gate

    # Slip bn equals summary bn (schema keyref) and the year/counts appear.
    assert return_data.summary.account_bn == return_data.slips[0].account_bn
    assert b"<tx_yr>2025</tx_yr>" in xml_bytes
    assert b"<slp_cnt>2</slp_cnt>" in xml_bytes
    # Fees for services (box 048) and self-employed commissions (box 020) elements.
    assert b"<fee_or_oth_srvc_amt>5000.00</fee_or_oth_srvc_amt>" in xml_bytes
    assert b"<self_empl_cmsn_amt>12000.00</self_empl_cmsn_amt>" in xml_bytes


def test_xml_individual_gets_placeholder_bn(initialized_db: Path) -> None:
    """An individual recipient emits the real SIN and the CRA placeholder BN."""
    save_employer(_employer(), db_path=initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    xml_bytes = t4a_xml_string(assemble_t4a_xml(TAX_YEAR, db_path=initialized_db))
    assert b"<sin>046454286</sin>" in xml_bytes
    assert b"<rcpnt_bn>000000000RP0000</rcpnt_bn>" in xml_bytes  # placeholder BN


def test_xml_business_gets_placeholder_sin(initialized_db: Path) -> None:
    """A business recipient emits the real BN and the CRA placeholder SIN."""
    save_employer(_employer(), db_path=initialized_db)
    create_t4a_slip(_business(), db_path=initialized_db)
    xml_bytes = t4a_xml_string(assemble_t4a_xml(TAX_YEAR, db_path=initialized_db))
    assert b"<sin>000000000</sin>" in xml_bytes  # placeholder SIN
    assert b"<rcpnt_bn>987654321RC0001</rcpnt_bn>" in xml_bytes


def test_generate_writes_file(initialized_db: Path, tmp_path: Path) -> None:
    save_employer(_employer(), db_path=initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    out = generate_t4a_xml(TAX_YEAR, tmp_path / "t4a.xml", db_path=initialized_db)
    assert out.is_file()
    assert out.read_bytes().startswith(b"<?xml")


def test_no_mixed_report_types_guard() -> None:
    """The return-level guard forbids mixing original and amended/cancelled slips."""
    from payette.output.t4_xml import T4XmlTransmitter
    from payette.output.t4a_xml import T4AXmlReturn, T4AXmlSlip, T4AXmlSummary

    tx = T4XmlTransmitter(
        account_bn15="123456789RP0001",
        submission_ref="T4A2025",
        summary_count=1,
        language="E",
        name="Acme",
        country_code="CAN",
        contact_name="Jane",
        contact_area_code="613",
        contact_phone="555-1234",
        contact_extension=None,
        contact_email="p@acme.example",
    )
    original = T4AXmlSlip(
        account_bn="123456789RP0001",
        surname="Smith",
        recipient_sin="046454286",
        report_type_code="O",
        box_048_fees_for_services=Decimal("100.00"),
    )
    amended = original.model_copy(update={"report_type_code": "A"})
    summary = T4AXmlSummary(
        account_bn="123456789RP0001",
        payer_name_lines=["Acme"],
        contact_name="Jane",
        contact_area_code="613",
        contact_phone="555-1234",
        tax_year=TAX_YEAR,
        slip_count=2,
        report_type_code="O",
    )
    with pytest.raises(T4AXmlError, match="must not mix"):
        T4AXmlReturn(transmitter=tx, slips=[original, amended], summary=summary)


# ── PDF rendering ────────────────────────────────────────────────────────────


def _pdf_text(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    return "\n".join(page.extract_text() for page in reader.pages)


def test_slips_pdf_shows_boxes_and_sin(initialized_db: Path, tmp_path: Path) -> None:
    save_employer(_employer(), db_path=initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    slip_data, _ = assemble_t4a_documents(TAX_YEAR, db_path=initialized_db)
    out = render_t4a_slips(slip_data, tmp_path / "t4a_slips.pdf")
    text = _pdf_text(out)
    assert "Statement of Pension" in text
    assert "5,000.00" in text  # box 048
    assert "046 454 286" in text  # SIN grouped (a T4A legitimately shows it)
    assert "Box 048" in text


def test_summary_pdf(initialized_db: Path, tmp_path: Path) -> None:
    save_employer(_employer(), db_path=initialized_db)
    create_t4a_slip(_individual(), db_path=initialized_db)
    create_t4a_slip(_business(), db_path=initialized_db)
    _, summary_data = assemble_t4a_documents(TAX_YEAR, db_path=initialized_db)
    out = render_t4a_summary(summary_data, tmp_path / "t4a_summary.pdf")
    text = _pdf_text(out)
    assert "T4A Summary" in text
    assert "Number of T4A slips filed: 2" in text


def test_render_empty_slips_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No T4A slips"):
        render_t4a_slips([], tmp_path / "none.pdf")


def test_build_root_no_slips_raises() -> None:
    from payette.output.t4_xml import T4XmlTransmitter
    from payette.output.t4a_xml import T4AXmlReturn, T4AXmlSummary, build_t4a_xml

    tx = T4XmlTransmitter(
        account_bn15="123456789RP0001",
        submission_ref="T4A2025",
        summary_count=1,
        language="E",
        name="Acme",
        country_code="CAN",
        contact_name="Jane",
        contact_area_code="613",
        contact_phone="555-1234",
        contact_extension=None,
        contact_email="p@acme.example",
    )
    summary = T4AXmlSummary(
        account_bn="123456789RP0001",
        payer_name_lines=["Acme"],
        contact_name="Jane",
        contact_area_code="613",
        contact_phone="555-1234",
        tax_year=TAX_YEAR,
        slip_count=0,
    )
    with pytest.raises(T4AXmlError, match="at least one slip"):
        build_t4a_xml(T4AXmlReturn(transmitter=tx, slips=[], summary=summary))
