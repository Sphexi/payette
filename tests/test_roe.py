"""Tests for the Record of Employment (ROE) path.

Covers, with extra rigor on the computed money/serialization path:

* ROE field computation from finalized pay-run history — blocks 10/11/12,
  15A/15B/15C, block-6 mapping, the pay-period window cap, and incomplete-hours
  handling.
* :class:`~payette.models.roe.RoeData` validation (SIN, reason code, date order,
  the block-18-required-for-``K`` rule, negative amounts, empty periods).
* Assembly + persistence (``save_roe`` writing ``roe`` + ``roe_pay_period``).
* The perpetual retention of ``pay_line.insurable_hours``.
* The ROE data-entry sheet PDF text and the ROE Web bulk-XML structure, plus the
  XSD acceptance gate (skipped until the Service Canada schema is vendored).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from payette.db import connect, execute, fetch_all, fetch_one
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.models.roe import RoeData, RoePayPeriod, sat_reason_code
from payette.output.roe import render_roe_sheet
from payette.output.roe_xml import roe_xml_string
from payette.services import create_employee, save_employer
from payette.services.payruns import get_lines, insert_pay_line
from payette.services.roe import (
    NoEmployerProfileError,
    NoRoeHistoryError,
    assemble_roe,
    compute_roe_history,
    save_roe,
)

_SIN = "046454286"  # a Luhn-valid test SIN


def _make_employer(db: Path) -> None:
    save_employer(
        Employer(
            legal_name="Acme Widgets Ltd",
            business_number="123456789",
            rp_account="RP0001",
            address_line1="1 Main St",
            city="Toronto",
            province="ON",
            postal_code="M5H2N2",
            contact_name="Pat Manager",
            contact_phone="416-555-0000",
        ),
        db_path=db,
    )


def _make_employee(db: Path, *, pay_period: int = 26, pay_type: str = "salary") -> int:
    employee = create_employee(
        Employee(
            employee_number="E001",
            first_name="Jane",
            middle_name="Q",
            last_name="Doe",
            sin=_SIN,
            date_of_birth=date(1985, 6, 15),
            address_line1="5 Oak Ave",
            city="Toronto",
            province="ON",
            postal_code="M4C1A1",
            province_of_employment="ON",
            pay_period=pay_period,
            pay_rate=Decimal("2000.00"),
            pay_type=pay_type,
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            hire_date=date(2024, 1, 8),
            termination_date=date(2026, 6, 26),
            status="terminated",
        ),
        db_path=db,
    )
    assert employee.id is not None
    return employee.id


def _seed_runs(
    db: Path,
    employee_id: int,
    periods: list[tuple[date, date, date, Decimal, Decimal | None]],
    *,
    pay_period: int = 26,
    origin: str = "imported",
) -> None:
    """Seed finalized runs, one pay line each: (pay_date, start, end, gross, hours)."""
    with connect(db) as conn:
        conn.execute("BEGIN")
        for pay_date, start, end, gross, hours in periods:
            cursor = execute(
                conn,
                "INSERT INTO pay_run "
                "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'finalized', ?)",
                (
                    pay_date.isoformat(),
                    start.isoformat(),
                    end.isoformat(),
                    pay_period,
                    origin,
                    datetime.now(UTC).isoformat(),
                ),
            )
            run_id = cursor.lastrowid
            insert_pay_line(
                conn,
                PayLine(
                    pay_run_id=run_id,
                    employee_id=employee_id,
                    origin=origin,
                    gross=gross,
                    federal_tax=Decimal("300.00"),
                    provincial_tax=Decimal("100.00"),
                    cpp=Decimal("120.00"),
                    cpp2=Decimal("0"),
                    ei=Decimal("33.00"),
                    net=Decimal("1447.00"),
                    td1_federal_claim_code=1,
                    td1_provincial_claim_code=1,
                    province_of_employment="ON",
                    insurable_hours=hours,
                ),
            )
        conn.execute("COMMIT")


_THREE_BIWEEKLY = [
    (date(2026, 5, 29), date(2026, 5, 16), date(2026, 5, 29), Decimal("2000.00"), Decimal("75")),
    (date(2026, 6, 12), date(2026, 5, 30), date(2026, 6, 12), Decimal("2000.00"), Decimal("80")),
    (date(2026, 6, 26), date(2026, 6, 13), date(2026, 6, 26), Decimal("2100.00"), Decimal("70")),
]


# ── Computation ───────────────────────────────────────────────────────────────


def test_compute_history_blocks(initialized_db: Path) -> None:
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)

    comp = compute_roe_history(employee_id, db_path=initialized_db)

    assert comp.pay_period_type == "Biweekly"
    assert comp.total_insurable_hours == Decimal("225")  # 75 + 80 + 70
    assert comp.hours_complete is True
    assert comp.total_insurable_earnings == Decimal("6100.00")  # 2000 + 2000 + 2100
    assert comp.final_earnings == Decimal("2100.00")  # most recent period
    assert comp.first_day_worked == date(2024, 1, 8)  # employee hire date
    assert comp.last_day_paid == date(2026, 6, 26)  # termination date
    assert comp.final_pay_period_end == date(2026, 6, 26)
    # Block 15C: period 1 is the most recent period.
    assert [p.period_number for p in comp.pay_periods] == [1, 2, 3]
    assert comp.pay_periods[0].insurable_earnings == Decimal("2100.00")
    assert comp.pay_periods[0].period_end == date(2026, 6, 26)


def test_compute_history_caps_window(initialized_db: Path) -> None:
    """Biweekly reports at most the last 27 pay periods (block 15A/15C window)."""
    employee_id = _make_employee(initialized_db)
    periods = []
    for i in range(30):  # 30 biweekly runs
        end = date(2026, 1, 2) + (i * (date(2026, 1, 15) - date(2026, 1, 1)))
        start = end - (date(2026, 1, 14) - date(2026, 1, 1))
        periods.append((end, start, end, Decimal("2000.00"), Decimal("80")))
    _seed_runs(initialized_db, employee_id, periods)

    comp = compute_roe_history(employee_id, db_path=initialized_db)

    assert len(comp.pay_periods) == 27
    assert comp.total_insurable_hours == Decimal("2160")  # 27 * 80
    assert comp.total_insurable_earnings == Decimal("54000.00")  # 27 * 2000


def test_compute_history_incomplete_hours(initialized_db: Path) -> None:
    """Salaried lines with no recorded hours leave block 15A incomplete."""
    employee_id = _make_employee(initialized_db)
    periods = [(d, s, e, g, None) for (d, s, e, g, _h) in _THREE_BIWEEKLY]
    _seed_runs(initialized_db, employee_id, periods)

    comp = compute_roe_history(employee_id, db_path=initialized_db)

    assert comp.hours_complete is False
    assert comp.total_insurable_hours == Decimal("0")
    assert comp.total_insurable_earnings == Decimal("6100.00")


def test_compute_history_no_runs_raises(initialized_db: Path) -> None:
    employee_id = _make_employee(initialized_db)
    with pytest.raises(NoRoeHistoryError):
        compute_roe_history(employee_id, db_path=initialized_db)


# ── Assembly ──────────────────────────────────────────────────────────────────


def test_assemble_roe_full(initialized_db: Path) -> None:
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)

    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)

    assert roe.employer_name == "Acme Widgets Ltd"
    assert roe.payroll_account == "123456789RP0001"  # composed BN15
    assert roe.employee_sin == _SIN
    assert roe.reason_code == "A"
    assert roe.pay_period_type == "Biweekly"
    assert roe.total_insurable_earnings == Decimal("6100.00")
    assert len(roe.pay_periods) == 3
    assert roe.issuer_name == "Pat Manager"


def test_assemble_roe_overrides(initialized_db: Path) -> None:
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)

    roe = assemble_roe(
        employee_id,
        reason_code="E",
        last_day_paid=date(2026, 6, 30),
        total_insurable_hours=Decimal("240"),
        vacation_pay=Decimal("1500.00"),
        occupation="Widget Assembler",
        db_path=initialized_db,
    )

    assert roe.last_day_paid == date(2026, 6, 30)  # override wins over computed
    assert roe.total_insurable_hours == Decimal("240")  # operator override
    assert roe.vacation_pay == Decimal("1500.00")
    assert roe.occupation == "Widget Assembler"


def test_assemble_roe_without_employer_raises(initialized_db: Path) -> None:
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    with pytest.raises(NoEmployerProfileError):
        assemble_roe(employee_id, reason_code="A", db_path=initialized_db)


def test_assemble_roe_reason_k_requires_comment(initialized_db: Path) -> None:
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)

    with pytest.raises(ValueError, match="block 18 comment"):
        assemble_roe(employee_id, reason_code="K", db_path=initialized_db)

    roe = assemble_roe(
        employee_id, reason_code="K", comment="Position eliminated", db_path=initialized_db
    )
    assert roe.comment == "Position eliminated"


# ── Persistence ───────────────────────────────────────────────────────────────


def test_save_roe_persists_rows(initialized_db: Path) -> None:
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)

    roe_id = save_roe(roe, employee_id, db_path=initialized_db)

    with connect(initialized_db) as conn:
        row = fetch_one(conn, "SELECT * FROM roe WHERE id = ?", (roe_id,))
        periods = fetch_all(
            conn,
            "SELECT * FROM roe_pay_period WHERE roe_id = ? ORDER BY period_number",
            (roe_id,),
        )
    assert row is not None
    assert row["reason_code"] == "A"
    assert row["status"] == "issued"
    assert row["total_insurable_earnings"] == "6100.00"
    assert row["pay_period_type"] == "Biweekly"
    assert len(periods) == 3
    assert periods[0]["insurable_earnings"] == "2100.00"  # period 1, most recent
    assert periods[0]["insurable_hours"] == "70"


def test_pay_line_retains_insurable_hours(initialized_db: Path) -> None:
    """A pay line round-trips its insurable hours; the default is None."""
    employee_id = _make_employee(initialized_db)
    with connect(initialized_db) as conn:
        conn.execute("BEGIN")
        cursor = execute(
            conn,
            "INSERT INTO pay_run "
            "(pay_date, period_start, period_end, pay_period, origin, status, created_at) "
            "VALUES ('2026-06-26', '2026-06-13', '2026-06-26', 26, 'imported', 'finalized', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        run_id = cursor.lastrowid
        insert_pay_line(
            conn,
            PayLine(
                pay_run_id=run_id,
                employee_id=employee_id,
                origin="imported",
                gross=Decimal("2000.00"),
                federal_tax=Decimal("0"),
                provincial_tax=Decimal("0"),
                cpp=Decimal("0"),
                cpp2=Decimal("0"),
                ei=Decimal("0"),
                net=Decimal("2000.00"),
                td1_federal_claim_code=1,
                td1_provincial_claim_code=1,
                province_of_employment="ON",
                insurable_hours=Decimal("72.50"),
            ),
        )
        conn.execute("COMMIT")

    lines = get_lines(run_id, db_path=initialized_db)
    assert lines[0].insurable_hours == Decimal("72.50")


# ── RoeData model validation ──────────────────────────────────────────────────


def _valid_roe_kwargs() -> dict[str, object]:
    return {
        "employer_name": "Acme Widgets Ltd",
        "employee_sin": _SIN,
        "employee_first_name": "Jane",
        "employee_last_name": "Doe",
        "pay_period_type": "Biweekly",
        "first_day_worked": date(2024, 1, 8),
        "last_day_paid": date(2026, 6, 26),
        "final_pay_period_end": date(2026, 6, 26),
        "total_insurable_hours": Decimal("225"),
        "total_insurable_earnings": Decimal("6100.00"),
        "pay_periods": (RoePayPeriod(period_number=1, insurable_earnings=Decimal("2100.00")),),
        "reason_code": "A",
        "final_earnings": Decimal("2100.00"),
    }


def test_roedata_rejects_bad_sin() -> None:
    kwargs = _valid_roe_kwargs()
    kwargs["employee_sin"] = "123456789"  # fails Luhn
    with pytest.raises(ValueError, match="check-digit"):
        RoeData(**kwargs)  # type: ignore[arg-type]


def test_roedata_rejects_unknown_reason() -> None:
    kwargs = _valid_roe_kwargs()
    kwargs["reason_code"] = "Z"
    with pytest.raises(ValueError, match="Unknown ROE reason"):
        RoeData(**kwargs)  # type: ignore[arg-type]


def test_roedata_rejects_first_after_last() -> None:
    kwargs = _valid_roe_kwargs()
    kwargs["first_day_worked"] = date(2027, 1, 1)
    with pytest.raises(ValueError, match="first day worked"):
        RoeData(**kwargs)  # type: ignore[arg-type]


def test_roedata_rejects_empty_periods() -> None:
    kwargs = _valid_roe_kwargs()
    kwargs["pay_periods"] = ()
    with pytest.raises(ValueError, match="at least one pay period"):
        RoeData(**kwargs)  # type: ignore[arg-type]


def test_roedata_rejects_negative_amount() -> None:
    kwargs = _valid_roe_kwargs()
    kwargs["total_insurable_earnings"] = Decimal("-1.00")
    with pytest.raises(ValueError, match="negative"):
        RoeData(**kwargs)  # type: ignore[arg-type]


def test_sat_reason_code() -> None:
    assert sat_reason_code("A") == "A00"
    assert sat_reason_code("k") == "K00"
    with pytest.raises(ValueError, match="Unknown ROE reason"):
        sat_reason_code("Z")


# ── Output: data-entry sheet ──────────────────────────────────────────────────


def _pdf_text(path: Path) -> str:
    pypdf = pytest.importorskip("pypdf")
    return "".join(page.extract_text() for page in pypdf.PdfReader(str(path)).pages)


def _tokens(text: str) -> set[str]:
    """Return the stripped, non-empty lines of extracted PDF text as a set.

    The ROE facsimile boxes (:mod:`payette.output.facsimile`) render a block
    number as a standalone token on its own line, separate from its bilingual
    caption — the old "Block N" label style is gone. Comparing against this line
    set avoids false positives from a block number that also happens to appear
    inside an amount or elsewhere in the text.
    """
    return {line.strip() for line in text.splitlines() if line.strip()}


def test_roe_sheet_pdf_text(initialized_db: Path, tmp_path: Path) -> None:
    pytest.importorskip("pypdf")
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)

    out = render_roe_sheet(roe, tmp_path / "roe.pdf")
    text = _pdf_text(out)
    tokens = _tokens(text)

    assert "Record of Employment" in text
    assert "046 454 286" in text  # SIN formatted (block 8)
    assert "15A" in tokens
    assert "Total insurable hours" in text  # block 15A bilingual (English) caption
    assert "Biweekly" in text
    assert "6,100.00" in text  # block 15B total


def test_roe_sheet_pdf_block_numbers_and_bilingual_captions(
    initialized_db: Path, tmp_path: Path
) -> None:
    """Every referenced block number renders as a standalone facsimile token."""
    pytest.importorskip("pypdf")
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)

    out = render_roe_sheet(roe, tmp_path / "roe.pdf")
    text = _pdf_text(out)
    tokens = _tokens(text)

    for number in ("8", "10", "11", "15A", "15B", "16"):
        assert number in tokens, f"block {number} missing from the facsimile"

    # Bilingual captions: an English label and its prescribed French counterpart.
    assert "Social Insurance Number" in text
    assert "Numéro d'assurance sociale" in text  # French caption for block 8


def test_roe_sheet_pdf_pay_period_table_renders(initialized_db: Path, tmp_path: Path) -> None:
    """The block-15C per-pay-period grid renders one row per reported period."""
    pytest.importorskip("pypdf")
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)
    assert len(roe.pay_periods) == 3

    out = render_roe_sheet(roe, tmp_path / "roe.pdf")
    text = _pdf_text(out)
    tokens = _tokens(text)

    # Period numbers 1-3 render as their own row entries, plus each period's
    # ending date and formatted earnings.
    assert {"1", "2", "3"} <= tokens
    assert "2,100.00" in text
    assert "2,000.00" in text


# ── Output: bulk XML ──────────────────────────────────────────────────────────


def test_roe_xml_structure(initialized_db: Path) -> None:
    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)

    root = ET.fromstring(roe_xml_string(roe))

    assert root.tag == "ROEHEADER"
    assert root.attrib["FileVersion"] == "2.0"
    assert root.attrib["SoftwareVendor"] == "Payette"
    record = root.find("ROE")
    assert record is not None
    assert record.findtext("B8") == _SIN  # SIN belongs on the ROE
    assert record.findtext("B6") == "B"  # biweekly code
    assert record.findtext("B16") == "A00"  # SAT reason code
    assert record.findtext("B15B") == "6100.00"
    periods = record.findall("B15C/PP")
    assert len(periods) == 3
    assert periods[0].findtext("PPNumber") == "1"
    assert periods[0].findtext("Amount") == "2100.00"
    # Banking details never appear on a ROE.
    assert "account" not in roe_xml_string(roe).decode().lower()


def test_roe_xml_validates_against_schema(initialized_db: Path) -> None:
    """Acceptance gate: validate the ROE XML against the Service Canada XSD.

    Skips until the login-gated ROE Web payroll-extract schema is vendored locally.
    """
    schema_dir = Path("docs/roe-schema")
    xsds = sorted(schema_dir.glob("*.xsd")) if schema_dir.exists() else []
    if not xsds:
        pytest.skip("ROE payroll-extract XSD not vendored yet (ROE Web login-gated)")
    xmlschema = pytest.importorskip("xmlschema")

    _make_employer(initialized_db)
    employee_id = _make_employee(initialized_db)
    _seed_runs(initialized_db, employee_id, _THREE_BIWEEKLY)
    roe = assemble_roe(employee_id, reason_code="A", db_path=initialized_db)

    schema = xmlschema.XMLSchema(str(xsds[0]))
    schema.validate(roe_xml_string(roe))
