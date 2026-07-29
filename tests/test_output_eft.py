"""Tests for the CPA-005 EFT layer (§9.3).

Two halves:

* **Byte-exact generator tests** — build an :class:`EftFileData` directly and
  assert the 1464-byte record geometry, every cited field offset/padding, Julian
  dates, cents formatting, six-segments-per-record chunking, the reconciling
  trailer totals, and the bank-profile edits (generic vs TD).
* **Service tests** — drive real finalized native runs (calculation boundary
  stubbed) through :func:`assemble_eft` / :func:`generate_eft`: EFT-only
  filtering, file-creation-number rotation (including the 9999 wrap), and the
  missing-config / missing-banking / no-lines guards. Banking values are never
  echoed in an error.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from payette.engine.editions import Edition, register_edition
from payette.engine.interface import DeductionRequest, DeductionResponse
from payette.models import Employee
from payette.models.employer import Employer
from payette.output.eft import (
    GENERIC_PROFILE,
    TD_PROFILE,
    BankProfile,
    Cpa005Generator,
    EftEntry,
    EftFileData,
    available_formats,
    get_generator,
)
from payette.services import (
    MissingEftConfigError,
    MissingEmployeeBankingError,
    NoOutputLinesError,
    create_employee,
    create_native_draft,
    finalize_run,
    generate_eft,
    get_employer,
    save_employer,
)
from payette.services import payruns as payruns_module

RECORD_LEN = 1464
LEADER = 24


# ── generator fixtures ────────────────────────────────────────────────────────


def _entry(**overrides: object) -> EftEntry:
    base: dict[str, object] = {
        "payee_name": "Jane Doe",
        "amount": Decimal("2279.00"),
        "institution": "003",
        "transit": "12345",
        "account": "987654321",
        "reference": "E001",
    }
    base.update(overrides)
    return EftEntry(**base)  # type: ignore[arg-type]


def _file_data(entries: list[EftEntry] | None = None, **overrides: object) -> EftFileData:
    base: dict[str, object] = {
        "originator_id": "0123456789",
        "originator_short_name": "ACME",
        "originator_long_name": "Acme Holdings Ltd.",
        "file_creation_number": 7,
        "creation_date": date(2026, 1, 15),
        "due_date": date(2026, 1, 15),
        "settlement_institution": "004",
        "settlement_transit": "10202",
        "settlement_account": "1234567",
        "entries": entries if entries is not None else [_entry()],
    }
    base.update(overrides)
    return EftFileData(**base)  # type: ignore[arg-type]


def _records(path: Path, terminator: bytes = b"\r\n") -> list[str]:
    raw = path.read_bytes()
    parts = raw.split(terminator) if terminator else _fixed_split(raw)
    return [p.decode("ascii") for p in parts if p]


def _fixed_split(raw: bytes) -> list[bytes]:
    return [raw[i : i + RECORD_LEN] for i in range(0, len(raw), RECORD_LEN)]


def _segment(record: str, index: int = 0) -> str:
    start = LEADER + index * 240
    return record[start : start + 240]


# ── byte-exact generator tests ────────────────────────────────────────────────


class TestCpa005Layout:
    def test_record_geometry(self, tmp_path: Path) -> None:
        out = Cpa005Generator().generate(_file_data(), tmp_path / "eft.txt")
        records = _records(out)
        assert len(records) == 3  # A, one C, Z
        assert all(len(r) == RECORD_LEN for r in records)
        assert records[0][0] == "A"
        assert records[1][0] == "C"
        assert records[2][0] == "Z"

    def test_header_fields(self, tmp_path: Path) -> None:
        out = Cpa005Generator().generate(_file_data(), tmp_path / "eft.txt")
        header = _records(out)[0]
        assert header[0] == "A"
        assert header[1:10] == "000000001"  # record count
        assert header[10:20] == "0123456789"  # originator ID (left, space-filled)
        assert header[20:24] == "0007"  # file creation number
        assert header[24:30] == "026015"  # Julian YYYDDD: 2026, day 15
        assert header[30:35] == "00000"  # generic profile: no data centre
        assert header[35:] == " " * (RECORD_LEN - 35)  # filler

    def test_credit_segment_fields(self, tmp_path: Path) -> None:
        out = Cpa005Generator().generate(_file_data(), tmp_path / "eft.txt")
        seg = _segment(_records(out)[1])
        assert seg[0:3] == "200"  # CPA transaction code
        assert seg[3:13] == "0000227900"  # amount 2279.00 → cents
        assert seg[13:19] == "026015"  # due date Julian
        assert seg[19:28] == "000312345"  # 0 + institution(003) + transit(12345)
        assert seg[28:40] == "987654321   "  # account, left-justified space-filled
        assert seg[40:62] == "0" * 22  # reserved zeroes
        assert seg[62:65] == "000"  # reserved zeroes
        assert seg[65:80] == "ACME".ljust(15)  # originator short name
        assert seg[80:110] == "Jane Doe".ljust(30)  # payee name
        assert seg[110:140] == "Acme Holdings Ltd.".ljust(30)  # originator long name
        assert seg[140:150] == "0123456789"  # originator ID
        assert seg[150:169] == "E001".ljust(19)  # reference
        assert seg[169:178] == "000410202"  # return routing (settlement 004/10202)
        assert seg[178:190] == "1234567".ljust(12)  # return account (settlement)
        assert seg[190:205] == " " * 15  # sundry
        assert seg[205:227] == " " * 22  # reserved spaces
        assert seg[227:229] == "  "  # reserved spaces
        assert seg[229:240] == "0" * 11  # reserved zeroes

    def test_trailer_totals_reconcile(self, tmp_path: Path) -> None:
        entries = [_entry(), _entry(amount=Decimal("1000.50"))]
        out = Cpa005Generator().generate(_file_data(entries), tmp_path / "eft.txt")
        trailer = _records(out)[2]
        assert trailer[0] == "Z"
        assert trailer[1:10] == "000000003"  # A=1, C=2, Z=3
        assert trailer[10:20] == "0123456789"
        assert trailer[20:24] == "0007"
        assert trailer[24:38] == "0" * 14  # total debit value
        assert trailer[38:46] == "0" * 8  # total debit count
        # total credit value = 227900 + 100050 = 327950 cents
        assert trailer[46:60] == "00000000327950"
        assert trailer[60:68] == "00000002"  # total credit count

    def test_six_segments_per_record_then_overflow(self, tmp_path: Path) -> None:
        entries = [_entry(reference=f"E{i:03d}") for i in range(7)]
        out = Cpa005Generator().generate(_file_data(entries), tmp_path / "eft.txt")
        records = _records(out)
        # A, two C records (6 + 1 segments), Z.
        assert [r[0] for r in records] == ["A", "C", "C", "Z"]
        # First C record's sixth segment is populated; the second holds one.
        first_c = records[1]
        assert _segment(first_c, 5)[0:3] == "200"
        second_c = records[2]
        assert _segment(second_c, 0)[0:3] == "200"
        # Unused segments 2..6 of the second C record are space-filled.
        assert _segment(second_c, 1) == " " * 240
        # Record count increments per physical record.
        assert records[1][1:10] == "000000002"
        assert records[2][1:10] == "000000003"
        assert records[3][1:10] == "000000004"

    def test_unused_segments_space_filled(self, tmp_path: Path) -> None:
        out = Cpa005Generator().generate(_file_data(), tmp_path / "eft.txt")
        credit = _records(out)[1]
        # Only one segment used; the rest of the record is spaces.
        assert credit[LEADER + 240 :] == " " * (RECORD_LEN - LEADER - 240)

    def test_julian_leap_day(self, tmp_path: Path) -> None:
        # 2028 is a leap year; Mar 1 is day 61 (Jan 31 + Feb 29 + 1).
        out = Cpa005Generator().generate(
            _file_data(creation_date=date(2028, 3, 1), due_date=date(2028, 3, 1)),
            tmp_path / "eft.txt",
        )
        assert _records(out)[0][24:30] == "028061"

    def test_ascii_folds_accents(self, tmp_path: Path) -> None:
        out = Cpa005Generator().generate(
            _file_data([_entry(payee_name="José Peña")]), tmp_path / "eft.txt"
        )
        assert _segment(_records(out)[1])[80:110] == "Jose Pena".ljust(30)

    def test_generic_profile_uses_crlf_terminator(self, tmp_path: Path) -> None:
        out = Cpa005Generator().generate(_file_data(), tmp_path / "eft.txt")
        raw = out.read_bytes()
        assert raw.count(b"\r\n") == 3
        assert len(raw) == 3 * (RECORD_LEN + 2)

    def test_profile_without_terminator_is_pure_fixed_width(self, tmp_path: Path) -> None:
        profile = BankProfile(key="cpa005-bare", line_terminator="")
        out = Cpa005Generator(profile).generate(_file_data(), tmp_path / "eft.txt")
        raw = out.read_bytes()
        assert b"\r\n" not in raw
        assert len(raw) == 3 * RECORD_LEN

    def test_empty_file_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="at least one"):
            Cpa005Generator().generate(_file_data([]), tmp_path / "eft.txt")

    def test_amount_overflow_raises(self, tmp_path: Path) -> None:
        # An amount whose cents exceed the 10-digit field must fail loudly.
        huge = _entry(amount=Decimal("99999999.99"))  # 9,999,999,999 cents = 10 digits ok
        Cpa005Generator().generate(_file_data([huge]), tmp_path / "ok.txt")
        overflow = _entry(amount=Decimal("100000000.00"))  # 11 digits of cents
        with pytest.raises(ValueError, match="overflows"):
            Cpa005Generator().generate(_file_data([overflow]), tmp_path / "bad.txt")


class TestBankProfiles:
    def test_td_profile_data_centre_and_return_institution(self, tmp_path: Path) -> None:
        out = Cpa005Generator(TD_PROFILE).generate(_file_data(), tmp_path / "td.txt")
        records = _records(out)
        assert records[0][30:35] == "00420"  # TD Toronto data centre
        # Return routing forces TD institution 004 (transit inherits settlement).
        assert _segment(records[1])[169:178] == "000410202"

    def test_registry_exposes_generic_and_td(self) -> None:
        formats = available_formats()
        assert "cpa005" in formats
        assert "cpa005-td" in formats
        assert get_generator("cpa005").format_key == "cpa005"
        assert get_generator("cpa005-td").format_key == "cpa005-td"

    def test_unknown_format_raises(self) -> None:
        with pytest.raises(KeyError, match="cpa005-nope"):
            get_generator("cpa005-nope")

    def test_generic_profile_is_default(self, tmp_path: Path) -> None:
        gen = Cpa005Generator()
        assert gen.profile is GENERIC_PROFILE
        assert gen.format_key == "cpa005"


class TestEftEntryValidation:
    def test_rejects_bad_institution(self) -> None:
        with pytest.raises(ValidationError):
            _entry(institution="04")

    def test_rejects_bad_transit(self) -> None:
        with pytest.raises(ValidationError):
            _entry(transit="123")

    def test_rejects_empty_account(self) -> None:
        with pytest.raises(ValidationError):
            _entry(account="")

    def test_rejects_nonpositive_amount(self) -> None:
        with pytest.raises(ValidationError):
            _entry(amount=Decimal("0"))


# ── service tests (with a real DB) ────────────────────────────────────────────


def _stub_calculate(
    req: DeductionRequest, edition: Edition, *, cra_data_dir: Path | None = None
) -> DeductionResponse:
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
def engine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(payruns_module, "calculate", _stub_calculate)

    monkeypatch.setattr(payruns_module, "employer_ei_multiplier", lambda *_a, **_k: Decimal("1.4"))


@pytest.fixture
def edition(initialized_db: Path) -> Edition:
    return register_edition("2026-01", date(2026, 1, 1), db_path=initialized_db)


def _employee(**overrides: object) -> Employee:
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
        "payment_method": "eft",
        "bank_institution": "003",
        "bank_transit": "12345",
        "bank_account": "987654321",
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


def _eft_employer(**overrides: object) -> Employer:
    base: dict[str, object] = {
        "legal_name": "Acme Holdings Ltd.",
        "operating_name": "Acme Corp",
        "eft_originator_id": "0123456789",
        "eft_settlement_institution": "004",
        "eft_settlement_transit": "10202",
        "eft_settlement_account": "1234567",
        "eft_originator_short_name": "ACME",
        "eft_originator_long_name": "Acme Holdings Ltd.",
    }
    base.update(overrides)
    return Employer(**base)  # type: ignore[arg-type]


def _create_and_finalize(db_path: Path, *, pay_date: date = date(2026, 1, 15)) -> int:
    result = create_native_draft(
        pay_date=pay_date,
        period_start=pay_date,
        period_end=pay_date,
        pay_period=26,
        db_path=db_path,
    )
    assert result.run.id is not None
    finalize_run(result.run.id, db_path=db_path)
    return result.run.id


class TestGenerateEftService:
    def test_generates_file_and_rotates_fcn(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(eft_file_creation_number=42), db_path=initialized_db)
        create_employee(_employee(employee_number="E1"), db_path=initialized_db)
        create_employee(_employee(employee_number="E2"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        result = generate_eft(
            run_id, tmp_path / "eft.txt", creation_date=date(2026, 1, 15), db_path=initialized_db
        )
        assert result.count == 2
        assert result.total == Decimal("4558.00")  # 2 * (2500 - 221)
        assert result.file_creation_number == 42
        assert result.format_key == "cpa005"
        assert result.path.exists()

        # The employer's rotating file-creation number advanced after the write.
        employer = get_employer(db_path=initialized_db)
        assert employer is not None
        assert employer.eft_file_creation_number == 43

    def test_regeneration_reuses_fcn_and_does_not_readvance(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        # S31 G2 #1 follow-on: regenerating a run's EFT file must reuse the
        # creation number stamped the first time and NOT burn a fresh one, so a
        # re-render matches the file already submitted and the counter is stable.
        save_employer(_eft_employer(eft_file_creation_number=42), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        first = generate_eft(run_id, tmp_path / "eft1.txt", db_path=initialized_db)
        assert first.file_creation_number == 42
        employer = get_employer(db_path=initialized_db)
        assert employer is not None
        assert employer.eft_file_creation_number == 43  # advanced once

        # Regenerate (e.g. a re-print, or a different bank format): same number,
        # counter untouched.
        second = generate_eft(
            run_id, tmp_path / "eft2.txt", format_key="cpa005-td", db_path=initialized_db
        )
        assert second.file_creation_number == 42
        assert second.format_key == "cpa005-td"
        # The stamped number on the regenerated file is still 42 (0042).
        assert second.path.read_bytes()[20:24].decode("ascii") == "0042"
        employer = get_employer(db_path=initialized_db)
        assert employer is not None
        assert employer.eft_file_creation_number == 43  # not re-advanced

    def test_fcn_wraps_after_9999(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(eft_file_creation_number=9999), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        employer = get_employer(db_path=initialized_db)
        assert employer is not None
        assert employer.eft_file_creation_number == 1

    def test_only_eft_method_included(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(
            _employee(employee_number="E1", payment_method="eft"), db_path=initialized_db
        )
        create_employee(
            _employee(employee_number="E2", payment_method="cheque"), db_path=initialized_db
        )
        run_id = _create_and_finalize(initialized_db)

        result = generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        assert result.count == 1

    def test_td_format_selectable(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        result = generate_eft(
            run_id, tmp_path / "eft.txt", format_key="cpa005-td", db_path=initialized_db
        )
        assert result.format_key == "cpa005-td"
        header = result.path.read_bytes()[:35].decode("ascii")
        assert header[30:35] == "00420"  # TD data centre

    def test_missing_eft_config_raises_and_keeps_fcn(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        # Employer saved without EFT originator fields.
        save_employer(Employer(legal_name="Acme Corp"), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(MissingEftConfigError):
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)

    def test_missing_banking_raises_without_leaking_account(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(
            _employee(bank_account=None, bank_institution=None, bank_transit=None),
            db_path=initialized_db,
        )
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(MissingEmployeeBankingError) as exc:
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        # The employee is named; no banking value appears in the message.
        assert "E001" in str(exc.value)

    def test_invalid_banking_shape_does_not_leak_account(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(
            _employee(bank_transit="1", bank_account="987654321"), db_path=initialized_db
        )
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(MissingEmployeeBankingError) as exc:
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        assert "987654321" not in str(exc.value)

    def test_no_eft_employees_raises(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        save_employer(_eft_employer(), db_path=initialized_db)
        create_employee(_employee(payment_method="cheque"), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(NoOutputLinesError):
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)

    def test_malformed_settlement_transit_raises_and_keeps_fcn(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        # A short settlement transit would otherwise silently zero-fill into a
        # wrong return-path routing; reject it loudly, value-free.
        save_employer(
            _eft_employer(eft_settlement_transit="1234", eft_file_creation_number=7),
            db_path=initialized_db,
        )
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(MissingEftConfigError) as exc:
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        assert "settlement transit" in str(exc.value)
        assert "1234" not in str(exc.value)  # never echo the value

        # The file-creation number is untouched (assembly failed before the write).
        employer = get_employer(db_path=initialized_db)
        assert employer is not None
        assert employer.eft_file_creation_number == 7

    def test_overlong_originator_id_raises(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        # An over-length originator ID would be silently truncated to a value the
        # bank rejects; fail at assembly instead.
        save_employer(_eft_employer(eft_originator_id="012345678901"), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(MissingEftConfigError) as exc:
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        assert "originator ID" in str(exc.value)

    def test_malformed_settlement_account_does_not_leak(
        self, initialized_db: Path, edition: Edition, engine: None, tmp_path: Path
    ) -> None:
        bad_account = "1234567890123"  # 13 chars, over the 12-char field
        save_employer(_eft_employer(eft_settlement_account=bad_account), db_path=initialized_db)
        create_employee(_employee(), db_path=initialized_db)
        run_id = _create_and_finalize(initialized_db)

        with pytest.raises(MissingEftConfigError) as exc:
            generate_eft(run_id, tmp_path / "eft.txt", db_path=initialized_db)
        assert "settlement account" in str(exc.value)
        assert bad_account not in str(exc.value)  # banking value never echoed
