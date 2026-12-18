"""Tests for the RL-1 Sommaire (RLZ-1.S) PDF output.

Covers the Quebec parallel to the T4 Summary:

* :func:`payette.output.layouts.rlz_summary_fill.rlz_summary_instance` maps the
  employer identity, the online-slip count, and the line-17 annual totals (via
  ``form_money``) to the RLZ-1.S field names, and leaves the per-period grid /
  identification / deferred employer-contribution fields blank;
* the facsimile path renders the baked ``rl1_summary`` layout with those values;
* :func:`payette.output.form_templates.resolve_template` disambiguates the RL-1
  slip blank from the RLZ-1.S Sommaire blank when both are in the same folder;
* :func:`payette.output.rl1.generate_rl1_summary_pdf` produces a PDF via the
  facsimile fallback (no operator template configured), driven end-to-end from the
  DB fixtures the other RL-1 tests use.

Like :mod:`tests.test_output_rl1_pdf`, reportlab splits the baked French-primary
labels across glyphs, so label/name assertions compare a whitespace-squashed copy
while overlaid values (money in the ``dollars<space>cents`` format) appear intact.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pypdf

from payette.db import connect, execute
from payette.engine.interface import AnnualMaximums
from payette.models.employee import Employee
from payette.models.employer import Employer
from payette.models.payrun import PayLine
from payette.models.rl1 import RL1Summary
from payette.output.facsimile_render import load_layout, render_facsimile
from payette.output.form_templates import FORM_RL1, FORM_RL1_SUMMARY, resolve_template
from payette.output.layouts.rlz_summary_fill import rlz_summary_instance
from payette.output.rl1 import generate_rl1_summary_pdf
from payette.services import create_employee, save_employer
from payette.services.payruns import insert_pay_line

_YEAR_2025 = 2025

TAX_YEAR = 2025

_HIGH_MAX = AnnualMaximums(
    ympe=Decimal("1000000.00"),
    cpp_basic_exemption=Decimal("3500.00"),
    yampe=Decimal("1000000.00"),
    ei_max_insurable=Decimal("1000000.00"),
    qpip_max_insurable=Decimal("1000000.00"),
)


def _summary(**over: object) -> RL1Summary:
    base: dict[str, object] = {
        "tax_year": 2025,
        "slip_count": 3,
        "total_quebec_income_tax": Decimal("7200.00"),
        "qpp_employee": Decimal("3900.00"),
        "qpp_employer": Decimal("3900.00"),
        "qpip_employee": Decimal("300.00"),
        "qpip_employer": Decimal("420.00"),
    }
    base.update(over)
    return RL1Summary(**base)  # type: ignore[arg-type]


def _text(path: Path) -> str:
    reader = pypdf.PdfReader(str(path))
    return "\n".join(page.extract_text() for page in reader.pages)


def _squash(text: str) -> str:
    """Collapse all whitespace so a baked label survives reportlab's glyph splits."""
    return "".join(text.split())


# ── rlz_summary_instance field mapping ───────────────────────────────────────


def test_rlz_summary_instance_identity_and_count() -> None:
    """Employer identity and the online-slip count map to the RLZ-1.S fields."""
    inst = rlz_summary_instance(
        _summary(),
        employer_name="Acme Widgets Québec Inc.",
        employer_line1="123 rue Principale",
        employer_city="Montréal",
        employer_postal="H2X 1Y4",
    )
    assert inst["nom"] == "Acme Widgets Québec Inc."
    assert inst["adresse"] == "123 rue Principale, Montréal"  # city folded onto one line
    assert inst["cp"] == "H2X 1Y4"
    assert inst["support2"] == "3"  # line 2: RL slips filed online = slip_count


def test_rlz_summary_instance_line17_totals() -> None:
    """Line-17 totals compute (QPP incl. employer/QPP2, QPIP, tax, FSS, grand) via form_money."""
    inst = rlz_summary_instance(_summary(), employer_name="Acme")
    # QPP = employee + employer, base + QPP2 = 3900 + 3900 + 0 + 0.
    assert inst["total17_1"] == "7800 00"
    # QPIP = employee + employer = 300 + 420.
    assert inst["total17_2"] == "720 00"
    # Québec income tax.
    assert inst["total17_3"] == "7200 00"
    # FSS / health services fund — deferred, held at 0.
    assert inst["total17_4"] == "0 00"
    # Grand total = 7800 + 720 + 7200 + 0.
    assert inst["total17_5"] == "15720 00"


def test_rlz_summary_instance_includes_qpp2_in_column_b() -> None:
    """QPP2 (employee + employer) folds into the column-B QPP total (total17_1)."""
    inst = rlz_summary_instance(
        _summary(qpp2_employee=Decimal("50.00"), qpp2_employer=Decimal("50.00")),
        employer_name="Acme",
    )
    # 3900 + 3900 + 50 + 50 = 7900.00.
    assert inst["total17_1"] == "7900 00"


def test_rlz_summary_instance_leaves_grid_and_deferred_blank() -> None:
    """The per-period grid, identification, paper count and deferred fields stay blank."""
    inst = rlz_summary_instance(
        _summary(),
        employer_name="Acme",
        employer_line1="123 rue Principale",
        employer_city="Montréal",
        employer_postal="H2X 1Y4",
    )
    # No per-remittance-period grid rows (lines 5-16, deferred).
    assert not any(key.startswith("ligne") for key in inst)
    # Identification / transmitter / paper-count fields are not populated.
    for absent in ("neq", "no_ident1", "no_ident3", "no_prod", "support1"):
        assert absent not in inst


def test_rlz_summary_instance_omits_address_when_absent() -> None:
    """With no address parts the ``adresse``/``cp`` fields are omitted, not blank strings."""
    inst = rlz_summary_instance(_summary(), employer_name="Acme")
    assert "adresse" not in inst
    assert "cp" not in inst


# ── facsimile rendering ──────────────────────────────────────────────────────


def test_facsimile_renders_totals_and_identity(tmp_path: Path) -> None:
    """The baked rl1_summary layout renders the identity and line-17 totals."""
    inst = rlz_summary_instance(
        _summary(),
        employer_name="Acme Widgets Quebecoise",
        employer_line1="123 rue Principale",
        employer_city="Montreal",
        employer_postal="H2X1Y4",
    )
    out = render_facsimile(load_layout("rl1_summary"), [inst], tmp_path / "rlz.pdf")
    reader = pypdf.PdfReader(str(out))
    assert len(reader.pages) == 1

    text = _text(out)
    squashed = _squash(text)
    # A baked French/English caption survives (the RLZ-1.S column-F caption).
    assert "RL-1Summary" in squashed
    # Overlaid values in the dollars<space>cents format land intact.
    assert "7800 00" in text  # column B QPP total
    assert "720 00" in text  # column C QPIP total
    assert "7200 00" in text  # column D Quebec income tax
    assert "15720 00" in text  # column F grand total
    # The employer name (an overlaid value) survives intact.
    assert "AcmeWidgetsQuebecoise" in squashed


# ── template disambiguation ──────────────────────────────────────────────────


def test_resolve_template_disambiguates_slip_and_summary(tmp_path: Path) -> None:
    """The RL-1 slip blank and the RLZ-1.S blank resolve to their own forms."""
    slip = tmp_path / "RL-1(2025-10)DXV.pdf"
    summary = tmp_path / "RLZ-1.S-V(2025-10)DXI.pdf"
    slip.write_bytes(b"%PDF-1.4\n")
    summary.write_bytes(b"%PDF-1.4\n")

    assert resolve_template(FORM_RL1, tax_year=_YEAR_2025, templates_dir=tmp_path) == slip
    assert (
        resolve_template(FORM_RL1_SUMMARY, tax_year=_YEAR_2025, templates_dir=tmp_path) == summary
    )


def test_resolve_template_summary_alone(tmp_path: Path) -> None:
    """Only the RLZ-1.S present: the slip form resolves to nothing, the summary to itself."""
    summary = tmp_path / "RLZ-1.S-V(2025-10)DXI.pdf"
    summary.write_bytes(b"%PDF-1.4\n")
    assert resolve_template(FORM_RL1, tax_year=_YEAR_2025, templates_dir=tmp_path) is None
    assert (
        resolve_template(FORM_RL1_SUMMARY, tax_year=_YEAR_2025, templates_dir=tmp_path) == summary
    )


# ── end-to-end via the DB (facsimile fallback) ───────────────────────────────


def _make_qc_employee(number: str, sin: str) -> int:
    employee = create_employee(
        Employee(
            employee_number=number,
            first_name="Marie",
            last_name="Tremblay",
            sin=sin,
            date_of_birth=date(1985, 6, 15),
            province_of_employment="QC",
            pay_period=12,
            pay_rate=Decimal("5000.00"),
            pay_type="salary",
            td1_federal_claim_code=1,
            td1_provincial_claim_code=1,
            address_line1="9 Rue Principale",
            city="Montréal",
            province="QC",
            postal_code="H2X1Y4",
            dental_benefit_code=2,
        )
    )
    assert employee.id is not None
    return employee.id


def _qc_line(employee_id: int, run_id: int) -> PayLine:
    return PayLine(
        pay_run_id=run_id,
        employee_id=employee_id,
        origin="native",
        gross=Decimal("5000.00"),
        bonus=Decimal("0"),
        federal_tax=Decimal("700.00"),
        provincial_tax=Decimal("400.00"),  # Quebec income tax → RL-1 box E
        cpp=Decimal("300.00"),  # QPP → box 17 / RL-1 B.A
        cpp2=Decimal("15.00"),
        ei=Decimal("80.00"),
        rpp=Decimal("50.00"),
        union_dues=Decimal("25.00"),
        charitable_donations=Decimal("10.00"),
        qpip=Decimal("22.00"),
        employer_qpip=Decimal("31.00"),
        other_deductions=Decimal("0"),
        net=Decimal("3388.00"),
        employer_cpp=Decimal("300.00"),
        employer_cpp2=Decimal("15.00"),
        employer_ei=Decimal("112.00"),
        td1_federal_claim_code=1,
        td1_provincial_claim_code=1,
        province_of_employment="QC",
    )


def _insert_qc_run(db_path: Path, employee_id: int, pay_date: date) -> int:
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
            insert_pay_line(conn, _qc_line(employee_id, run_id))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return run_id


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


def test_generate_rl1_summary_pdf_facsimile(initialized_db: Path, tmp_path: Path) -> None:
    """generate_rl1_summary_pdf writes a facsimile PDF (no template configured)."""
    emp = _make_qc_employee("E001", "046454286")
    save_employer(_employer(), db_path=initialized_db)
    _insert_qc_run(initialized_db, emp, date(TAX_YEAR, 1, 31))

    out = tmp_path / "rlz1s.pdf"
    result = generate_rl1_summary_pdf(TAX_YEAR, out, maximums=_HIGH_MAX, db_path=initialized_db)
    assert result == out
    assert out.read_bytes().startswith(b"%PDF")

    text = _text(out)
    squashed = _squash(text)
    # Employer operating name flows onto the RLZ-1.S payer box (an overlaid value).
    assert "Fromagerie" in squashed
    # Line-17 totals for one QC month: QPP = 300+300+15+15 = 630; QPIP = 22+31 = 53;
    # Quebec tax = 400; grand total = 630 + 53 + 400 = 1083.
    assert "630 00" in text
    assert "53 00" in text
    assert "400 00" in text
    assert "1083 00" in text
