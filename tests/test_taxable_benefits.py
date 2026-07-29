"""Tests for taxable benefits & Other Information (T4130/RC4120).

Money-path rigor across the whole benefit path:

* the per-benefit CRA treatment resolved at line build (T4130) — box-14 inclusion,
  CPP pensionability, and the EI insurability rule (auto never; housing only when
  cash earnings are also paid in the period);
* the engine-request folding in the native pay run (a non-cash benefit raises the
  income-tax/CPP/EI base for withholding but not cash gross/net);
* the year-end box aggregation (box 14 / 24 / 26 include the benefit correctly);
* the ``OtherInformation`` XML group — element mapping, the ≤6/no-duplicate guards,
  the >6-code overflow onto a continuation slip, validated against the CRA XSD, and
  reconciliation of the split slips back to the employee's YTD.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, execute, fetch_all
from payette.engine.editions import Edition, register_edition
from payette.engine.interface import AnnualMaximums, DeductionRequest, DeductionResponse
from payette.models.benefit import (
    BENEFIT_SPECS,
    BenefitInput,
    BenefitType,
    PayBenefit,
    benefit_is_insurable,
)
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import LineInput
from payette.output.t4_xml import (
    MAX_OTHER_INFORMATION_PER_SLIP,
    OtherInfo,
    T4XmlReturn,
    T4XmlSlip,
    T4XmlSummary,
    T4XmlTransmitter,
    chunk_other_information,
    overflow_slip,
    t4_xml_string,
)
from payette.services import create_employee, save_employer
from payette.services import payruns as payruns_module
from payette.services.payruns import create_native_draft
from payette.services.yearend import assemble_t4_xml, compute_t4_slips

TAX_YEAR = 2026

_HIGH_MAX = AnnualMaximums(
    ympe=Decimal("1000000.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("1000000.00"),
    ei_max_insurable=Decimal("1000000.00"),
    qpip_max_insurable=Decimal("1000000.00"),
)


# ── Part 1: per-benefit CRA treatment (T4130) ────────────────────────────────


def test_automobile_treatment_non_cash() -> None:
    """Auto benefit: code 34, in box 14, pensionable, never EI-insurable (T4130)."""
    benefit = PayBenefit.resolve(
        BenefitType.AUTOMOBILE,
        Decimal("500.00"),
        pay_line_id=1,
        cash_earnings=Decimal("5000.00"),
    )
    assert benefit.oi_code == 34
    assert benefit.in_box14 is True
    assert benefit.pensionable is True
    assert benefit.insurable is False  # non-cash automobile is a hard EI "no"


def test_housing_insurable_only_with_cash_earnings() -> None:
    """Housing benefit: code 30, insurable iff cash earnings are also paid (T4130 fn9)."""
    with_cash = PayBenefit.resolve(
        BenefitType.HOUSING_BOARD_LODGING,
        Decimal("800.00"),
        pay_line_id=1,
        cash_earnings=Decimal("3000.00"),
    )
    no_cash = PayBenefit.resolve(
        BenefitType.HOUSING_BOARD_LODGING,
        Decimal("800.00"),
        pay_line_id=1,
        cash_earnings=Decimal("0"),
    )
    assert with_cash.oi_code == 30
    assert with_cash.pensionable is True
    assert with_cash.insurable is True
    assert no_cash.insurable is False


def test_benefit_is_insurable_helper() -> None:
    assert benefit_is_insurable(BenefitType.AUTOMOBILE, cash_earnings=Decimal("100")) is False
    assert (
        benefit_is_insurable(BenefitType.HOUSING_BOARD_LODGING, cash_earnings=Decimal("100"))
        is True
    )
    assert (
        benefit_is_insurable(BenefitType.HOUSING_BOARD_LODGING, cash_earnings=Decimal("0")) is False
    )


def test_only_two_benefit_types_are_defined() -> None:
    """Decision #C: only automobile and housing/board & lodging ship (no silent extras)."""
    assert set(BENEFIT_SPECS) == {BenefitType.AUTOMOBILE, BenefitType.HOUSING_BOARD_LODGING}


def test_benefit_input_rejects_negative_amount() -> None:
    with pytest.raises(ValueError, match="not be negative"):
        BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("-1.00"))


# ── Part 2: OtherInformation model / serializer units ────────────────────────


def test_other_info_rejects_unknown_code() -> None:
    with pytest.raises(ValueError, match="no CRA T4 XML element"):
        OtherInfo(code=99, amount=Decimal("1.00"))


def test_other_info_rejects_negative_amount() -> None:
    with pytest.raises(ValueError, match="not be negative"):
        OtherInfo(code=34, amount=Decimal("-1.00"))


def test_chunk_sums_duplicate_codes_and_orders() -> None:
    chunks = chunk_other_information(
        [
            OtherInfo(code=34, amount=Decimal("100.00")),
            OtherInfo(code=30, amount=Decimal("50.00")),
            OtherInfo(code=34, amount=Decimal("25.00")),
        ]
    )
    assert len(chunks) == 1
    codes = [(oi.code, oi.amount) for oi in chunks[0]]
    # Summed per code (34 → 125) and ordered by code ascending.
    assert codes == [(30, Decimal("50.00")), (34, Decimal("125.00"))]


def test_chunk_splits_beyond_six_codes() -> None:
    items = [OtherInfo(code=c, amount=Decimal("10.00")) for c in (30, 31, 32, 34, 40, 42, 66, 67)]
    chunks = chunk_other_information(items)
    assert [len(c) for c in chunks] == [MAX_OTHER_INFORMATION_PER_SLIP, 2]


def test_t4xmlslip_rejects_more_than_six_codes() -> None:
    too_many = [OtherInfo(code=c, amount=Decimal("1.00")) for c in (30, 31, 32, 34, 40, 42, 66)]
    with pytest.raises(ValueError, match="at most 6"):
        _bare_slip(other_information=too_many)


def test_t4xmlslip_rejects_duplicate_code() -> None:
    with pytest.raises(ValueError, match="must not repeat"):
        _bare_slip(
            other_information=[
                OtherInfo(code=34, amount=Decimal("1.00")),
                OtherInfo(code=34, amount=Decimal("2.00")),
            ]
        )


def test_build_slip_emits_oth_info_elements() -> None:
    slip = _bare_slip(
        box_14_employment_income=Decimal("6000.00"),
        other_information=[
            OtherInfo(code=34, amount=Decimal("500.00")),
            OtherInfo(code=30, amount=Decimal("800.00")),
        ],
    )
    xml = t4_xml_string(_return_with([slip])).decode("utf-8")
    assert "<OTH_INFO>" in xml
    assert "<prsnl_vhcl_amt>500.00</prsnl_vhcl_amt>" in xml  # code 34
    assert "<hm_brd_lodg_amt>800.00</hm_brd_lodg_amt>" in xml  # code 30


def test_overflow_slip_zeroes_boxes_and_carries_codes() -> None:
    primary = _bare_slip(
        box_14_employment_income=Decimal("6000.00"),
        box_26_cpp_pensionable=Decimal("6000.00"),
        rpp_dpsp_registration_number="1234567",
        other_information=[OtherInfo(code=30, amount=Decimal("1.00"))],
    )
    extra = [OtherInfo(code=42, amount=Decimal("2.00"))]
    cont = overflow_slip(primary, extra)
    assert cont.surname == primary.surname
    assert cont.sin == primary.sin
    assert cont.box_14_employment_income == Decimal("0")
    assert cont.box_26_cpp_pensionable == Decimal("0")
    assert cont.rpp_dpsp_registration_number is None
    assert cont.other_information == extra


# ── Part 3: native pay-run engine folding (recording engine) ─────────────────


class _RecordingEngine:
    """Deterministic stand-in for the calculation boundary that records requests."""

    def __init__(self) -> None:
        self.requests: list[DeductionRequest] = []

    def __call__(
        self, req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
    ) -> DeductionResponse:
        self.requests.append(req)
        return DeductionResponse(
            federal_tax=Decimal("100.00"),
            provincial_tax=Decimal("50.00"),
            total_tax=Decimal("150.00"),
            cpp_total=Decimal("55.00"),
            cpp_base_portion=Decimal("55.00"),
            cpp2=Decimal("0.00"),
            ei_premium=Decimal("16.00"),
            total_deductions=Decimal("221.00"),
            bonus_tax=None,
            annual_taxable_income=Decimal("0"),
            basic_federal_tax=Decimal("0"),
            annual_federal_tax=Decimal("0"),
            basic_provincial_tax=Decimal("0"),
            annual_provincial_tax=Decimal("0"),
        )


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _RecordingEngine:
    stub = _RecordingEngine()
    monkeypatch.setattr(payruns_module, "calculate", stub)
    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))
    return stub


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _employee(**over: object) -> int:
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": "046454286",
        "date_of_birth": date(1990, 3, 4),
        "province_of_employment": "ON",
        "pay_period": 26,
        "pay_rate": Decimal("2500.00"),
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
        "dental_benefit_code": 2,
    }
    base.update(over)
    created = create_employee(Employee(**base))  # type: ignore[arg-type]
    assert created.id is not None
    return created.id


def test_native_line_folds_automobile_benefit(
    initialized_db: Path, edition: Edition, engine: _RecordingEngine
) -> None:
    """Auto benefit raises the tax/CPP base but not the EI base or cash net."""
    emp = _employee()
    create_native_draft(
        pay_date=date(TAX_YEAR, 1, 15),
        period_start=date(TAX_YEAR, 1, 1),
        period_end=date(TAX_YEAR, 1, 15),
        pay_period=26,
        line_inputs={
            emp: LineInput(
                employee_id=emp,
                benefits=[BenefitInput(benefit_type=BenefitType.AUTOMOBILE, amount=Decimal("400"))],
            )
        },
        db_path=initialized_db,
    )
    req = engine.requests[-1]
    # Tax base (gross_pay) and pensionable both include the benefit; insurable does
    # not (auto is a non-cash, non-insurable benefit).
    assert req.gross_pay == Decimal("2900.00")  # 2500 + 400
    assert req.pensionable_earnings == Decimal("2900.00")
    assert req.insurable_earnings == Decimal("2500.00")

    with connect(initialized_db) as conn:
        rows = fetch_all(
            conn,
            "SELECT benefit_type, oi_code, pensionable, insurable, amount FROM pay_benefit",
        )
    assert len(rows) == 1
    assert rows[0]["oi_code"] == 34
    assert bool(rows[0]["pensionable"]) is True
    assert bool(rows[0]["insurable"]) is False


def test_native_line_without_benefit_leaves_overrides_none(
    initialized_db: Path, edition: Edition, engine: _RecordingEngine
) -> None:
    """No benefits → the request matches the pre-benefits path (overrides stay None)."""
    emp = _employee()
    create_native_draft(
        pay_date=date(TAX_YEAR, 1, 15),
        period_start=date(TAX_YEAR, 1, 1),
        period_end=date(TAX_YEAR, 1, 15),
        pay_period=26,
        line_inputs={emp: LineInput(employee_id=emp)},
        db_path=initialized_db,
    )
    req = engine.requests[-1]
    assert req.gross_pay == Decimal("2500.00")
    assert req.pensionable_earnings is None
    assert req.insurable_earnings is None
    with connect(initialized_db) as conn:
        assert fetch_all(conn, "SELECT * FROM pay_benefit") == []


# ── Part 4: year-end box aggregation, XSD gate, overflow reconciliation ───────


def _make_yearend_employee(number: str, sin: str) -> int:
    created = create_employee(
        Employee(
            employee_number=number,
            first_name="Jane",
            last_name="Doe",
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
        )
    )
    assert created.id is not None
    return created.id


def _insert_finalized_line_with_benefits(
    db_path: Path,
    employee_id: int,
    *,
    pay_date: date,
    gross: Decimal,
    benefits: list[tuple[int, Decimal, bool, bool]],
) -> None:
    """Insert a finalized native run + one line + pay_benefit rows.

    ``benefits`` items are ``(oi_code, amount, pensionable, insurable)``; all are
    treated as in box 14 (the shipped codes 30/34 are).
    """
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            run = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, 12, 'native', 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    pay_date.isoformat(),
                    datetime.now(UTC).isoformat(),
                ),
            )
            line = execute(
                conn,
                "INSERT INTO pay_line "
                "(pay_run_id, employee_id, origin, gross, bonus, federal_tax, provincial_tax, "
                " cpp, cpp2, ei, rpp, union_dues, net, employer_cpp, employer_cpp2, employer_ei, "
                " td1_federal_claim_code, td1_provincial_claim_code, province_of_employment) "
                "VALUES (?, ?, 'native', ?, '0', '700.00', '300.00', '300.00', '0', '80.00', "
                " '0', '0', ?, '300.00', '0', '112.00', 1, 1, 'ON')",
                (run.lastrowid, employee_id, str(gross), str(gross - Decimal("1380.00"))),
            )
            line_id = line.lastrowid
            for code, amount, pensionable, insurable in benefits:
                benefit_type = "automobile" if code == 34 else "housing_board_lodging"
                execute(
                    conn,
                    "INSERT INTO pay_benefit (pay_line_id, benefit_type, amount, oi_code, "
                    "in_box14, pensionable, insurable) VALUES (?, ?, ?, ?, 1, ?, ?)",
                    (line_id, benefit_type, str(amount), code, int(pensionable), int(insurable)),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def test_automobile_benefit_box_aggregation(initialized_db: Path) -> None:
    """Auto benefit adds to box 14 & box 26 (pensionable) but NOT box 24 (EI)."""
    emp = _make_yearend_employee("E001", "046454286")
    _insert_finalized_line_with_benefits(
        initialized_db,
        emp,
        pay_date=date(TAX_YEAR, 1, 31),
        gross=Decimal("5000.00"),
        benefits=[(34, Decimal("600.00"), True, False)],
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    assert len(slips) == 1
    slip = slips[0]
    assert slip.box_14_employment_income == Decimal("5600.00")  # 5000 + 600 benefit
    assert slip.box_26_cpp_pensionable == Decimal("5600.00")  # pensionable benefit added
    assert slip.box_24_ei_insurable == Decimal("5000.00")  # auto NOT insurable


def test_housing_benefit_with_cash_is_insurable(initialized_db: Path) -> None:
    """Housing benefit (paid with cash) adds to box 14, 26 AND box 24 (insurable)."""
    emp = _make_yearend_employee("E002", "046454286")
    _insert_finalized_line_with_benefits(
        initialized_db,
        emp,
        pay_date=date(TAX_YEAR, 1, 31),
        gross=Decimal("5000.00"),
        benefits=[(30, Decimal("400.00"), True, True)],
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    slip = slips[0]
    assert slip.box_14_employment_income == Decimal("5400.00")
    assert slip.box_26_cpp_pensionable == Decimal("5400.00")
    assert slip.box_24_ei_insurable == Decimal("5400.00")  # insurable (cash also paid)


def test_benefit_xml_validates_against_cra_xsd(initialized_db: Path) -> None:
    """A slip with Other Information codes still passes the CRA XSD gate."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.exists():
        pytest.skip("CRA XSD not vendored")

    save_employer(_employer_with_filing_info())
    emp = _make_yearend_employee("E003", "046454286")
    _insert_finalized_line_with_benefits(
        initialized_db,
        emp,
        pay_date=date(TAX_YEAR, 1, 31),
        gross=Decimal("5000.00"),
        benefits=[(34, Decimal("600.00"), True, False), (30, Decimal("400.00"), True, True)],
    )
    return_data = assemble_t4_xml(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = t4_xml_string(return_data)
    schema = xmlschema.XMLSchema(str(schema_path))
    schema.validate(xml_bytes)  # raises on any schema violation

    # One employee, two codes → a single slip (no overflow), both codes present.
    assert len(return_data.slips) == 1
    codes = {oi.code for oi in return_data.slips[0].other_information}
    assert codes == {30, 34}


def test_overflow_produces_valid_continuation_slip_reconciling_to_ytd() -> None:
    """>6 codes spill to a continuation slip; boxes appear once; codes total exactly."""
    xmlschema = pytest.importorskip("xmlschema")
    schema_path = Path("docs/cra-schema/T619_T4.xsd")
    if not schema_path.exists():
        pytest.skip("CRA XSD not vendored")

    codes = (30, 31, 32, 34, 40, 42, 66, 67)  # 8 distinct codes → overflow
    all_info = [OtherInfo(code=c, amount=Decimal(f"{c}.00")) for c in codes]
    chunks = chunk_other_information(all_info)
    assert [len(c) for c in chunks] == [6, 2]

    primary = _bare_slip(
        box_14_employment_income=Decimal("9000.00"),
        box_24_ei_insurable=Decimal("9000.00"),
        box_26_cpp_pensionable=Decimal("9000.00"),
        other_information=chunks[0],
    )
    continuation = overflow_slip(primary, chunks[1])
    return_data = _return_with([primary, continuation])

    # Box amounts are reported once (on the primary): the split slips still total
    # the employee's YTD box 14.
    total_box14 = primary.box_14_employment_income + continuation.box_14_employment_income
    assert total_box14 == Decimal("9000.00")
    # Every code survives across the split, exactly once, summing to its input.
    emitted = {oi.code: oi.amount for slip in return_data.slips for oi in slip.other_information}
    assert emitted == {c: Decimal(f"{c}.00") for c in codes}

    schema = xmlschema.XMLSchema(str(schema_path))
    schema.validate(t4_xml_string(return_data))


# ── Fixtures / builders for the XML unit tests ───────────────────────────────


def _bare_slip(**over: object) -> T4XmlSlip:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "surname": "Doe",
        "given_name": "Jane",
        "initial": None,
        "sin": "046454286",
        "employee_number": "E001",
        "province_of_employment": "ON",
        "dental_benefit_code": 2,
    }
    base.update(over)
    return T4XmlSlip(**base)  # type: ignore[arg-type]


def _return_with(slips: list[T4XmlSlip]) -> T4XmlReturn:
    transmitter = T4XmlTransmitter(
        account_bn15="123456789RP0001",
        submission_ref="T42026",
        summary_count=1,
        language="E",
        name="Acme",
        country_code="CAN",
        contact_name="Jane Manager",
        contact_area_code="613",
        contact_phone="555-1234",
        contact_extension=None,
        contact_email="payroll@acme.example",
    )
    summary = T4XmlSummary(
        account_bn="123456789RP0001",
        employer_name_lines=["Acme Widgets"],
        contact_name="Jane Manager",
        contact_area_code="613",
        contact_phone="555-1234",
        contact_extension=None,
        tax_year=TAX_YEAR,
        slip_count=len(slips),
    )
    return T4XmlReturn(transmitter=transmitter, slips=slips, summary=summary)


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
    )
