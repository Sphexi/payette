"""Tests for the RL-1 (Relevé 1) output, box mapping, and RQ XML.

Covers, against the isolated migrated test database:

* the **T4 box-22 fix** — a Quebec slip's box 22 excludes the Quebec provincial
  tax (federal only); a non-Quebec slip's box 22 still includes provincial tax;
* the RL-1 box A-W mapping reconciled to the stored QC slip / pay-line figures,
  and box E = the Quebec provincial income tax;
* the RL-1 Sommaire totals (employer-matched QPP/QPP2, summed employer QPIP,
  deferred FSS/labour/WSDRF);
* the refuse-to-file guards (missing SIN at the value object; box A zero with QC
  earnings at assembly);
* the RL-1 XSD acceptance gate — validated against the vendored Revenu Québec
  ``.xsd``, **skipped** while the partner-gated schema is absent (like the ROE
  gate).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from payette.db import connect, execute
from payette.engine.interface import AnnualMaximums
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.models.rl1 import RL1_SLIP_TYPE_BY_T4, RL1Slip
from payette.output.rl1 import (
    NoQuebecSlipsError,
    Rl1FilingError,
    assemble_rl1,
    generate_rl1_xml,
)
from payette.output.rl1_xml import rl1_xml_string
from payette.services import create_employee, save_employer
from payette.services.payruns import insert_pay_line
from payette.services.yearend import compute_t4_slips

TAX_YEAR = 2025

# Generous maximums so the base cases are not capped by box 24/26/56.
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
    province: str = "QC",
    last: str = "Tremblay",
    employment_code: int | None = None,
) -> int:
    employee = create_employee(
        Employee(
            employee_number=number,
            first_name="Marie",
            last_name=last,
            sin=sin,
            date_of_birth=date(1985, 6, 15),
            province_of_employment=province,
            pay_period=12,
            pay_rate=Decimal("5000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            address_line1="9 Rue Principale",
            city="Montréal",
            province=province,
            postal_code="H2X1Y4",
            dental_benefit_code=2,
            employment_code=employment_code,
        )
    )
    assert employee.id is not None
    return employee.id


def _qc_line(employee_id: int, run_id: int, **over: object) -> PayLine:
    """A finalized native Quebec pay line (QPP in ``cpp``/``cpp2``, QPIP in ``qpip``)."""
    base: dict[str, object] = {
        "pay_run_id": run_id,
        "employee_id": employee_id,
        "origin": "native",
        "gross": Decimal("5000.00"),
        "bonus": Decimal("0"),
        "federal_tax": Decimal("700.00"),
        "provincial_tax": Decimal("400.00"),  # Quebec income tax → RL-1 box E
        "cpp": Decimal("300.00"),  # QPP for a QC line → box 17 / RL-1 B.A
        "cpp2": Decimal("15.00"),  # QPP2 → box 17A / RL-1 B.B
        "ei": Decimal("80.00"),
        "rpp": Decimal("50.00"),
        "union_dues": Decimal("25.00"),
        "charitable_donations": Decimal("10.00"),
        "qpip": Decimal("22.00"),  # box 55 / RL-1 box H
        "employer_qpip": Decimal("31.00"),
        "other_deductions": Decimal("0"),
        "net": Decimal("3388.00"),
        "employer_cpp": Decimal("300.00"),
        "employer_cpp2": Decimal("15.00"),
        "employer_ei": Decimal("112.00"),
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
        "province_of_employment": "QC",
    }
    base.update(over)
    return PayLine(**base)  # type: ignore[arg-type]


def _insert_qc_run(
    db_path: Path,
    employee_id: int,
    lines: list[dict[str, object]],
    *,
    pay_date: date,
) -> int:
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            cursor = execute(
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
            run_id = cursor.lastrowid
            assert run_id is not None
            for over in lines:
                insert_pay_line(conn, _qc_line(employee_id, run_id, **over))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return run_id


def _add_benefit(db_path: Path, run_id: int, benefit_type: str, amount: str, oi_code: int) -> None:
    """Attach a taxable benefit to the (single) pay line of ``run_id``."""
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        row = execute(
            conn,
            "SELECT id FROM pay_line WHERE pay_run_id = ? ORDER BY id ASC LIMIT 1",
            (run_id,),
        ).fetchone()
        execute(
            conn,
            "INSERT INTO pay_benefit (pay_line_id, benefit_type, amount, oi_code, "
            "in_box14, pensionable, insurable) VALUES (?, ?, ?, ?, 1, 1, 0)",
            (row["id"], benefit_type, amount, oi_code),
        )
        conn.execute("COMMIT")


def _employer() -> Employer:
    return Employer(
        legal_name="Fromagerie Québécoise Inc",
        operating_name="Fromagerie",
        rp_account="123456789RP0001",
        address_line1="1 Rue de l'Usine",
        city="Québec",
        province="QC",
        postal_code="G1A1A1",
        contact_name="Jean Gestionnaire",
        contact_email="paie@fromagerie.example",
        contact_phone="(418) 555-1234",
        rpp_dpsp_registration_number="1234567",
    )


# ── T4 box-22 fix ───────────────────────────────────────────────────────────


def test_qc_t4_box22_excludes_quebec_tax(initialized_db: Path) -> None:
    """A QC slip's box 22 is FEDERAL income tax only — the Quebec tax is on RL-1 box E."""
    emp = _make_employee("E001", "046454286")
    _insert_qc_run(
        initialized_db,
        emp,
        [{"federal_tax": Decimal("700.00"), "provincial_tax": Decimal("400.00")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    slip = slips[0]
    assert slip.province_of_employment == "QC"
    # Box 22 = federal (700), NOT federal + provincial (1100).
    assert slip.box_22_income_tax == Decimal("700.00")


def test_non_qc_t4_box22_includes_provincial_tax(initialized_db: Path) -> None:
    """A non-Quebec slip's box 22 still includes provincial tax (unchanged behaviour)."""
    emp = _make_employee("E002", "046454286", province="ON")
    _insert_qc_run(
        initialized_db,
        emp,
        [
            {
                "federal_tax": Decimal("700.00"),
                "provincial_tax": Decimal("300.00"),
                "province_of_employment": "ON",
                "qpip": Decimal("0"),
                "employer_qpip": Decimal("0"),
            }
        ],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    slips, _ = compute_t4_slips(TAX_YEAR, _HIGH_MAX, db_path=initialized_db)
    slip = slips[0]
    assert slip.province_of_employment == "ON"
    # Box 22 = federal + provincial (700 + 300).
    assert slip.box_22_income_tax == Decimal("1000.00")


# ── RL-1 box mapping & reconciliation ────────────────────────────────────────


def test_rl1_boxes_reconcile_to_qc_slip(initialized_db: Path) -> None:
    """RL-1 boxes A-I/N map from the stored QC T4 slip and pay-line figures."""
    emp = _make_employee("E001", "046454286")
    save_employer(_employer(), db_path=initialized_db)
    # Two months so amounts accumulate.
    _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 2, 28))

    return_data = assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert len(return_data.slips) == 1
    slip = return_data.slips[0]
    assert slip.slip_type_code == "R"  # original (O → R)
    assert slip.box_a_employment_income == Decimal("10000.00")  # 2 x 5000
    assert slip.box_ba_qpp_contribution == Decimal("600.00")  # 2 x 300 QPP
    assert slip.box_bb_qpp2_contribution == Decimal("30.00")  # 2 x 15 QPP2
    assert slip.box_c_ei_premium == Decimal("160.00")  # 2 x 80
    assert slip.box_d_rpp_contribution == Decimal("100.00")  # 2 x 50
    # Box E = the Quebec PROVINCIAL income tax (not the federal box-22 figure).
    assert slip.box_e_quebec_income_tax == Decimal("800.00")  # 2 x 400
    assert slip.box_f_union_dues == Decimal("50.00")  # 2 x 25
    assert slip.box_g_qpp_pensionable_salary == Decimal("10000.00")  # box 26
    assert slip.box_h_qpip_premium == Decimal("44.00")  # 2 x 22
    assert slip.box_i_qpip_eligible_salary == Decimal("10000.00")  # box 56
    assert slip.box_n_charitable_donations == Decimal("20.00")  # 2 x 10
    # SIN carried on the slip — it belongs here.
    assert slip.sin == "046454286"


def test_rl1_boxes_v_w_from_taxable_benefits(initialized_db: Path) -> None:
    """RL-1 box V (meals/lodging) / box W (motor vehicle) come from the QC benefits."""
    emp = _make_employee("E001", "046454286")
    save_employer(_employer(), db_path=initialized_db)
    run_id = _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    _add_benefit(initialized_db, run_id, "housing_board_lodging", "600.00", 30)
    _add_benefit(initialized_db, run_id, "automobile", "450.00", 34)

    slip = assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db).slips[0]
    assert slip.box_v_meals_lodging == Decimal("600.00")
    assert slip.box_w_motor_vehicle == Decimal("450.00")


def test_rl1_summary_totals(initialized_db: Path) -> None:
    """The RL-1 Sommaire totals across slips; QPP/QPP2 employer = employee, QPIP summed."""
    emp1 = _make_employee("E001", "046454286")
    emp2 = _make_employee("E002", "193456787", last="Gagnon")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, emp1, [{}], pay_date=date(TAX_YEAR, 1, 31))
    _insert_qc_run(initialized_db, emp2, [{}], pay_date=date(TAX_YEAR, 2, 28))

    summary = assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db).summary
    assert summary.slip_count == 2
    assert summary.total_quebec_income_tax == Decimal("800.00")  # 2 x 400
    assert summary.qpp_employee == Decimal("600.00")  # 2 x 300
    assert summary.qpp_employer == summary.qpp_employee  # matched
    assert summary.qpp2_employee == Decimal("30.00")  # 2 x 15
    assert summary.qpp2_employer == summary.qpp2_employee
    assert summary.qpip_employee == Decimal("44.00")  # 2 x 22
    assert summary.qpip_employer == Decimal("62.00")  # 2 x 31 employer QPIP
    # FSS / labour-standards / WSDRF are not yet implemented (held at 0).
    assert summary.health_services_fund == Decimal("0")
    assert summary.labour_standards_contribution == Decimal("0")
    assert summary.wsdrf_contribution == Decimal("0")


def test_only_quebec_employees_get_rl1(initialized_db: Path) -> None:
    """A non-Quebec employee is excluded; only QC slips produce an RL-1."""
    qc = _make_employee("E001", "046454286")
    on = _make_employee("E002", "193456787", province="ON", last="Smith")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, qc, [{}], pay_date=date(TAX_YEAR, 1, 31))
    _insert_qc_run(
        initialized_db,
        on,
        [{"province_of_employment": "ON", "qpip": Decimal("0"), "employer_qpip": Decimal("0")}],
        pay_date=date(TAX_YEAR, 2, 28),
    )
    return_data = assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    assert len(return_data.slips) == 1
    assert return_data.slips[0].sin == "046454286"


def test_no_quebec_slips_raises(initialized_db: Path) -> None:
    """With no Quebec employee there is no RL-1 to file."""
    on = _make_employee("E001", "046454286", province="ON", last="Smith")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(
        initialized_db,
        on,
        [{"province_of_employment": "ON", "qpip": Decimal("0"), "employer_qpip": Decimal("0")}],
        pay_date=date(TAX_YEAR, 1, 31),
    )
    with pytest.raises(NoQuebecSlipsError):
        assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


# ── Refuse-to-file guards ────────────────────────────────────────────────────


def test_rl1_box_a_zero_with_earnings_refuses(initialized_db: Path) -> None:
    """Box A absent/zero while the employee has QC earnings refuses to file."""
    # A box-14-blank employment code (13, barber) suppresses box 14 → RL-1 box A
    # is zero, yet the employee has Quebec earnings — a refuse-to-file trigger.
    emp = _make_employee("E001", "046454286", employment_code=13)
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    with pytest.raises(Rl1FilingError, match="box A"):
        assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)


def test_rl1_slip_missing_sin_refuses_at_construction() -> None:
    """The RL-1 value object refuses a slip with a missing/invalid SIN."""
    with pytest.raises(ValidationError, match="9 numeric digits"):
        RL1Slip(last_name="Tremblay", sin="12345", box_a_employment_income=Decimal("5000.00"))


def test_rl1_slip_type_mapping() -> None:
    """The T4 report-type code maps to the RL-1 slip type (O→R, A→A, C→D)."""
    assert RL1_SLIP_TYPE_BY_T4 == {"O": "R", "A": "A", "C": "D"}


# ── XML serialization ────────────────────────────────────────────────────────


def test_rl1_xml_emits_boxes_and_sin(initialized_db: Path) -> None:
    """The RL-1 XML carries the provisional box tags, the SIN, and always box G/I."""
    emp = _make_employee("E001", "046454286")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))

    return_data = assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)
    xml_bytes = rl1_xml_string(return_data)
    text = xml_bytes.decode()
    assert "<rl1_box_a>5000.00</rl1_box_a>" in text
    assert "<rl1_box_e>400.00</rl1_box_e>" in text  # Quebec income tax
    assert "<rl1_box_g>" in text  # always emitted
    assert "<rl1_box_i>" in text  # always emitted
    assert "<rl1_sin>046454286</rl1_sin>" in text  # SIN belongs on the RL-1
    assert "<rlz_tot_qc_itx>400.00</rlz_tot_qc_itx>" in text  # summary total
    # Banking details never appear on an RL-1.
    assert "account" not in text.lower()


def test_generate_rl1_xml_writes_file(initialized_db: Path, tmp_path: Path) -> None:
    """generate_rl1_xml writes the RL-1 submission to the chosen path."""
    emp = _make_employee("E001", "046454286")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    out = tmp_path / "rl1.xml"
    result = generate_rl1_xml(TAX_YEAR, out, maximums=_HIGH_MAX, db_path=initialized_db)
    assert result == out
    assert out.read_bytes().startswith(b"<?xml")


# ── RL-1 XSD acceptance gate (skips until the RQ partner schema is vendored) ──


def test_rl1_xml_validates_against_schema(initialized_db: Path) -> None:
    """Acceptance gate: validate the RL-1 XML against the Revenu Québec XSD.

    Skips until the partner-gated (SW-10-V) RL-1 schema is vendored locally.
    Mirrors the ROE gate.
    """
    schema_dir = Path("docs/rq-schema")
    xsds = sorted(schema_dir.glob("*.xsd")) if schema_dir.exists() else []
    if not xsds:
        pytest.skip("RL-1 XSD not vendored yet (Revenu Québec partner-gated, SW-10-V)")
    xmlschema = pytest.importorskip("xmlschema")

    emp = _make_employee("E001", "046454286")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, emp, [{}], pay_date=date(TAX_YEAR, 1, 31))
    return_data = assemble_rl1(TAX_YEAR, maximums=_HIGH_MAX, db_path=initialized_db)

    schema = xmlschema.XMLSchema(str(xsds[0]))
    schema.validate(rl1_xml_string(return_data))
