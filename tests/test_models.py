"""Validation tests for the domain models and shared validators.

Covers the money/SIN/province/claim-code rules on
:class:`~payette.models.employer.Employer` and
:class:`~payette.models.employee.Employee`, the key/value round-trip on
:class:`~payette.models.settings.AppSettings`, and the standalone validators.
These are pure model tests — no database, no Qt.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from payette.models import AppSettings, Employee, Employer
from payette.models.validators import (
    normalize_postal_code,
    normalize_sin,
    parse_money,
)

# A SIN that passes the Luhn check (a well-known test value), and one that does
# not (same digits with the final check digit changed).
_VALID_SIN = "046454286"
_INVALID_CHECK_SIN = "046454287"


def _employee(**overrides: object) -> Employee:
    """Build a valid baseline employee, applying any field overrides."""
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": _VALID_SIN,
        "date_of_birth": date(1990, 3, 4),
        "province_of_employment": "ON",
        "pay_period": 26,
        "pay_rate": Decimal("2500.00"),
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


class TestSinValidator:
    """``normalize_sin`` — length, digits, Luhn, and PII-safe errors."""

    def test_accepts_and_canonicalises_spaced_sin(self) -> None:
        assert normalize_sin("046 454 286") == _VALID_SIN

    def test_accepts_hyphenated_sin(self) -> None:
        assert normalize_sin("046-454-286") == _VALID_SIN

    def test_rejects_wrong_length(self) -> None:
        with pytest.raises(ValueError, match="9 digits"):
            normalize_sin("12345")

    def test_rejects_bad_check_digit(self) -> None:
        with pytest.raises(ValueError, match="check-digit"):
            normalize_sin(_INVALID_CHECK_SIN)

    def test_error_never_contains_the_sin_value(self) -> None:
        # A SIN must never leak, including via a validation message.
        try:
            normalize_sin(_INVALID_CHECK_SIN)
        except ValueError as exc:
            assert _INVALID_CHECK_SIN not in str(exc)


class TestParseMoney:
    """``parse_money`` — Decimal-only, forgiving input, finite output."""

    def test_parses_plain_string(self) -> None:
        assert parse_money("1234.56") == Decimal("1234.56")

    def test_strips_currency_and_separators(self) -> None:
        assert parse_money(" $1,234.56 ") == Decimal("1234.56")

    def test_passes_through_decimal(self) -> None:
        assert parse_money(Decimal("10")) == Decimal("10")

    def test_rejects_blank(self) -> None:
        with pytest.raises(ValueError, match="blank"):
            parse_money("   ")

    def test_rejects_non_numeric(self) -> None:
        with pytest.raises(ValueError, match="valid number"):
            parse_money("abc")

    def test_rejects_nan(self) -> None:
        with pytest.raises(ValueError, match="finite"):
            parse_money(Decimal("NaN"))


class TestPostalCode:
    """``normalize_postal_code`` tidies the common Canadian case."""

    def test_formats_six_char_code(self) -> None:
        assert normalize_postal_code("k1a0b1") == "K1A 0B1"

    def test_leaves_foreign_code_uppercased(self) -> None:
        assert normalize_postal_code(" 90210 ") == "90210"


class TestEmployeeValidation:
    """Field-level rules on the employee model."""

    def test_baseline_is_valid(self) -> None:
        employee = _employee()
        assert employee.sin == _VALID_SIN
        assert employee.full_name == "Jane Doe"

    def test_full_name_includes_middle_name(self) -> None:
        assert _employee(middle_name="Q").full_name == "Jane Q Doe"

    def test_department_defaults_none_and_accepts_value(self) -> None:
        # Free-text cost-centre, optional (no engine effect).
        assert _employee().department is None
        assert _employee(department="Engineering").department == "Engineering"

    def test_accepts_quebec(self) -> None:
        """QC is an enabled jurisdiction; the model accepts it."""
        assert _employee(province_of_employment="QC").province_of_employment == "QC"

    def test_rejects_unknown_province(self) -> None:
        with pytest.raises(ValidationError, match="Unsupported province"):
            _employee(province_of_employment="ZZ")

    def test_rejects_unknown_pay_period(self) -> None:
        with pytest.raises(ValidationError, match="Unsupported pay period"):
            _employee(pay_period=13)

    def test_rejects_bad_pay_type(self) -> None:
        with pytest.raises(ValidationError, match="pay_type"):
            _employee(pay_type="contract")

    @pytest.mark.parametrize("code", [-1, 11])
    def test_rejects_out_of_range_claim_code(self, code: int) -> None:
        with pytest.raises(ValidationError):
            _employee(td1_federal_claim_code=code)

    def test_rejects_negative_money(self) -> None:
        with pytest.raises(ValidationError, match="negative"):
            _employee(additional_tax=Decimal("-1"))

    def test_money_fields_are_decimal(self) -> None:
        employee = _employee(pay_rate=Decimal("2500.00"))
        assert isinstance(employee.pay_rate, Decimal)

    def test_rejects_float_money(self) -> None:
        # Money never round-trips through binary float. The before-mode
        # guard rejects a raw float rather than silently coercing it to Decimal.
        with pytest.raises(ValidationError, match="not float"):
            _employee(pay_rate=2500.00)

    def test_accepts_human_typed_money_string(self) -> None:
        employee = _employee(pay_rate="$2,500.00")
        assert employee.pay_rate == Decimal("2500.00")

    def test_rejects_bad_status(self) -> None:
        with pytest.raises(ValidationError, match="status"):
            _employee(status="fired")

    def test_rejects_bad_payment_method(self) -> None:
        with pytest.raises(ValidationError, match="payment_method"):
            _employee(payment_method="wire")

    def test_employment_code_defaults_to_none(self) -> None:
        assert _employee().employment_code is None

    @pytest.mark.parametrize("code", [11, 14, 17])
    def test_accepts_valid_employment_code(self, code: int) -> None:
        assert _employee(employment_code=code).employment_code == code

    @pytest.mark.parametrize("code", [10, 18, 0])
    def test_rejects_out_of_range_employment_code(self, code: int) -> None:
        with pytest.raises(ValidationError, match="employment_code"):
            _employee(employment_code=code)


class TestEmployerValidation:
    """Field-level rules on the employer model."""

    def test_minimal_employer_is_valid(self) -> None:
        employer = Employer(legal_name="Acme Ltd")
        assert employer.id == 1
        assert employer.country == "CA"
        assert employer.eft_file_creation_number == 1

    def test_requires_legal_name(self) -> None:
        with pytest.raises(ValidationError):
            Employer(legal_name="")

    def test_normalises_default_province_case(self) -> None:
        assert Employer(legal_name="X", default_province="on").default_province == "ON"

    def test_accepts_quebec_default_province(self) -> None:
        """QC is an enabled jurisdiction; the employer accepts it."""
        assert Employer(legal_name="X", default_province="QC").default_province == "QC"

    def test_rejects_unknown_default_province(self) -> None:
        with pytest.raises(ValidationError, match="Unsupported province"):
            Employer(legal_name="X", default_province="ZZ")

    def test_blank_default_province_becomes_none(self) -> None:
        assert Employer(legal_name="X", default_province="").default_province is None

    @pytest.mark.parametrize("number", [0, 10000])
    def test_rejects_out_of_range_file_creation_number(self, number: int) -> None:
        with pytest.raises(ValidationError):
            Employer(legal_name="X", eft_file_creation_number=number)


class TestAppSettings:
    """Typed settings model and its key/value serialisation."""

    def test_defaults(self) -> None:
        settings = AppSettings()
        assert settings.payment_default == "ask"
        assert settings.default_bank_format == "cpa005"
        assert settings.paystub_show_ytd is True

    def test_round_trips_through_mapping(self) -> None:
        original = AppSettings(
            payment_default="both",
            next_cheque_number=250,
            default_province="BC",
            paystub_show_ytd=False,
        )
        restored = AppSettings.from_mapping(original.to_mapping())
        assert restored == original

    def test_from_partial_mapping_fills_defaults(self) -> None:
        settings = AppSettings.from_mapping({"payment_default": "eft"})
        assert settings.payment_default == "eft"
        assert settings.next_cheque_number == 1  # default preserved

    def test_from_empty_mapping_is_all_defaults(self) -> None:
        assert AppSettings.from_mapping({}) == AppSettings()

    def test_rejects_bad_payment_default(self) -> None:
        with pytest.raises(ValidationError, match="payment_default"):
            AppSettings(payment_default="maybe")

    def test_blank_default_province_serialises_to_empty_string(self) -> None:
        assert AppSettings().to_mapping()["default_province"] == ""

    def test_form_templates_dir_defaults_to_none(self) -> None:
        assert AppSettings().form_templates_dir is None

    def test_form_templates_dir_round_trips_through_mapping(self) -> None:
        original = AppSettings(form_templates_dir="C:/x")
        restored = AppSettings.from_mapping(original.to_mapping())
        assert restored == original
        assert restored.form_templates_dir == "C:/x"

    def test_form_templates_dir_empty_string_becomes_none(self) -> None:
        settings = AppSettings.from_mapping({"form_templates_dir": ""})
        assert settings.form_templates_dir is None
