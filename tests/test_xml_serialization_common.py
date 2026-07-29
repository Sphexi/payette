"""Tests for the shared XML serialization plumbing and its guards.

Covers the guards folded into :mod:`payette.output.xml_common`:

* Free-text fields are length-validated at construction against the CRA
  schema ``maxLength`` (char100Type = 100, char35Type = 35, char60Type = 60,
  char20Type = 20, char1Type = 1). A boundary-length value (exactly ``maxLength``)
  is accepted; one character over fails loudly with a value-free message (no PII).
* The shared amount formatter fails loud on a negative amount, raising
  each module's own error type.
* The corrected original-vs-amended consistency message describes the
  guarded condition (an original submission must carry an original summary).

The maxLengths are traced to the CRA XSD schema (``simple.xsd`` resolved via
``complex.xsd`` / ``t4.xsd`` / ``t4a.xsd``) — see :mod:`payette.output.xml_common`.
"""

from __future__ import annotations

from decimal import Decimal
from xml.etree import ElementTree as ET

import pytest

from payette.output.rl1_xml import RL1XmlError
from payette.output.rl1_xml import _fmt_amount as _rl1_fmt_amount
from payette.output.roe_xml import RoeXmlError
from payette.output.roe_xml import _fmt_amount as _roe_fmt_amount
from payette.output.t4_xml import (
    T4XmlError,
    T4XmlReturn,
    T4XmlSlip,
    T4XmlSummary,
    T4XmlTransmitter,
)
from payette.output.t4_xml import (
    _fmt_amount as _t4_fmt_amount,
)
from payette.output.t4a_xml import (
    T4AXmlError,
    T4AXmlSlip,
    T4AXmlSummary,
)
from payette.output.t4a_xml import (
    _fmt_amount as _t4a_fmt_amount,
)
from payette.output.xml_common import (
    MAX_CHAR35,
    MAX_CHAR100,
    XmlSerializationError,
    build_address_block,
    sub_opt,
    validate_text_length,
)

# ── Builders (minimal valid instances) ───────────────────────────────────────


def _slip(**over: object) -> T4XmlSlip:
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


def _summary(**over: object) -> T4XmlSummary:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "employer_name_lines": ["Acme Widgets"],
        "contact_name": "Jane Manager",
        "contact_area_code": "613",
        "contact_phone": "555-1234",
        "contact_extension": None,
        "tax_year": 2026,
        "slip_count": 1,
    }
    base.update(over)
    return T4XmlSummary(**base)  # type: ignore[arg-type]


def _transmitter(**over: object) -> T4XmlTransmitter:
    base: dict[str, object] = {
        "account_bn15": "123456789RP0001",
        "submission_ref": "SUB1",
        "summary_count": 1,
        "language": "E",
        "name": "Acme Widgets",
        "country_code": "CAN",
        "contact_name": "Jane Manager",
        "contact_area_code": "613",
        "contact_phone": "555-1234",
        "contact_extension": None,
        "contact_email": "payroll@acme.example",
    }
    base.update(over)
    return T4XmlTransmitter(**base)  # type: ignore[arg-type]


def _t4a_slip(**over: object) -> T4AXmlSlip:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "surname": "Roy",
        "given_name": "Paul",
        "recipient_sin": "046454286",
    }
    base.update(over)
    return T4AXmlSlip(**base)  # type: ignore[arg-type]


def _t4a_summary(**over: object) -> T4AXmlSummary:
    base: dict[str, object] = {
        "account_bn": "123456789RP0001",
        "payer_name_lines": ["Acme Widgets"],
        "contact_name": "Jane Manager",
        "contact_area_code": "613",
        "contact_phone": "555-1234",
        "tax_year": 2026,
        "slip_count": 1,
    }
    base.update(over)
    return T4AXmlSummary(**base)  # type: ignore[arg-type]


# ── R3: free-text length validation (T4 slip) ────────────────────────────────


def test_t4_slip_surname_boundary_accepted() -> None:
    # char100Type maxLength 100 — exactly 100 chars is valid.
    slip = _slip(surname="A" * MAX_CHAR100)
    assert len(slip.surname) == 100


def test_t4_slip_surname_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"surname .* at most 100 characters"):
        _slip(surname="A" * (MAX_CHAR100 + 1))


def test_t4_slip_over_length_message_carries_no_pii() -> None:
    # The value (a surname) must never appear in the error message.
    surname = "Z" * (MAX_CHAR100 + 1)
    with pytest.raises(ValueError) as excinfo:
        _slip(surname=surname)
    assert surname not in str(excinfo.value)


def test_t4_slip_given_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"given name .* at most 100 characters"):
        _slip(given_name="B" * (MAX_CHAR100 + 1))


def test_t4_slip_initial_over_length_rejected() -> None:
    # char1Type — a single character.
    with pytest.raises(ValueError, match=r"initial .* at most 1 character"):
        _slip(initial="AB")


def test_t4_slip_address_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"address field .* at most 100 characters"):
        _slip(address_line1="C" * (MAX_CHAR100 + 1))


def test_t4_slip_city_boundary_accepted() -> None:
    slip = _slip(city="D" * MAX_CHAR100)
    assert slip.city is not None and len(slip.city) == 100


def test_t4_slip_employee_number_over_length_rejected() -> None:
    # char20Type.
    with pytest.raises(ValueError, match=r"employee number .* at most 20 characters"):
        _slip(employee_number="E" * 21)


# ── R3: free-text length validation (T4 summary + transmitter) ───────────────


def test_t4_summary_employer_name_boundary_accepted() -> None:
    summary = _summary(employer_name_lines=["N" * MAX_CHAR100])
    assert len(summary.employer_name_lines[0]) == 100


def test_t4_summary_employer_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"employer name line .* at most 100 characters"):
        _summary(employer_name_lines=["N" * (MAX_CHAR100 + 1)])


def test_t4_summary_contact_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"contact name .* at most 100 characters"):
        _summary(contact_name="M" * (MAX_CHAR100 + 1))


def test_t4_transmitter_name_boundary_accepted() -> None:
    # Line1Type l1_nm is char35Type.
    tx = _transmitter(name="T" * MAX_CHAR35)
    assert tx.name is not None and len(tx.name) == 35


def test_t4_transmitter_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"transmitter name .* at most 35 characters"):
        _transmitter(name="T" * (MAX_CHAR35 + 1))


def test_t4_transmitter_contact_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"transmitter contact name .* at most 35 characters"):
        _transmitter(contact_name="C" * (MAX_CHAR35 + 1))


def test_t4_transmitter_contact_email_over_length_rejected() -> None:
    # char60Type.
    with pytest.raises(ValueError, match=r"contact email .* at most 60 characters"):
        _transmitter(contact_email="e" * 61)


# ── R3: free-text length validation (T4A slip + summary) ─────────────────────


def test_t4a_slip_surname_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"surname .* at most 100 characters"):
        _t4a_slip(surname="A" * (MAX_CHAR100 + 1))


def test_t4a_slip_business_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"business name .* at most 100 characters"):
        _t4a_slip(surname=None, business_name="B" * (MAX_CHAR100 + 1), recipient_sin="046454286")


def test_t4a_slip_account_number_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"recipient number .* at most 20 characters"):
        _t4a_slip(account_number="R" * 21)


def test_t4a_slip_boundary_accepted() -> None:
    slip = _t4a_slip(surname="A" * MAX_CHAR100)
    assert slip.surname is not None and len(slip.surname) == 100


def test_t4a_summary_payer_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"payer name line .* at most 100 characters"):
        _t4a_summary(payer_name_lines=["N" * (MAX_CHAR100 + 1)])


def test_t4a_summary_contact_name_over_length_rejected() -> None:
    with pytest.raises(ValueError, match=r"contact name .* at most 100 characters"):
        _t4a_summary(contact_name="M" * (MAX_CHAR100 + 1))


# ── D1: shared amount formatter fails loud on negatives, per-module type ──────


@pytest.mark.parametrize(
    ("fmt", "error_cls"),
    [
        (_t4_fmt_amount, T4XmlError),
        (_t4a_fmt_amount, T4AXmlError),
        (_rl1_fmt_amount, RL1XmlError),
        (_roe_fmt_amount, RoeXmlError),
    ],
)
def test_fmt_amount_negative_raises_module_error(fmt: object, error_cls: type[Exception]) -> None:
    with pytest.raises(error_cls, match=r"negative"):
        fmt(Decimal("-0.01"))  # type: ignore[operator]


def test_fmt_amount_two_decimals_round_half_up() -> None:
    assert _t4_fmt_amount(Decimal("1")) == "1.00"
    assert _t4_fmt_amount(Decimal("2.005")) == "2.01"


def test_module_errors_subclass_common_base() -> None:
    for cls in (T4XmlError, T4AXmlError, RL1XmlError, RoeXmlError):
        assert issubclass(cls, XmlSerializationError)


# ── D1: shared address/omit helpers ──────────────────────────────────────────


def test_build_address_block_omitted_when_all_empty() -> None:
    parent = ET.Element("Slip")
    result = build_address_block(
        parent,
        "EMPE_ADDR",
        line1=None,
        line2=None,
        city=None,
        province_code=None,
        country_code=None,
        postal_code=None,
    )
    assert result is None
    assert parent.find("EMPE_ADDR") is None


def test_build_address_block_country_alone_does_not_emit() -> None:
    # country_code is intentionally excluded from the emit test — it never stands
    # alone (matches the pre-refactor guard).
    parent = ET.Element("Slip")
    build_address_block(
        parent,
        "EMPE_ADDR",
        line1=None,
        line2=None,
        city=None,
        province_code=None,
        country_code="CAN",
        postal_code=None,
    )
    assert parent.find("EMPE_ADDR") is None


def test_sub_opt_drops_empty_and_none() -> None:
    parent = ET.Element("root")
    sub_opt(parent, "a", None)
    sub_opt(parent, "b", "")
    sub_opt(parent, "c", "value")
    assert [child.tag for child in parent] == ["c"]


def test_validate_text_length_accepts_none() -> None:
    assert validate_text_length(None, 5, "field") is None


# ── M4: corrected original-vs-amended consistency message ────────────────────


def test_original_slips_amended_summary_rejected_with_clear_message() -> None:
    # Guarded condition: every slip is original ('O') yet the summary is amended
    # ('A'). The message must name the actual condition (an original submission
    # must carry an original summary) and still cite the converse rule.
    with pytest.raises(T4XmlError) as excinfo:
        T4XmlReturn(
            transmitter=_transmitter(),
            slips=[_slip(report_type_code="O")],
            summary=_summary(report_type_code="A"),
        )
    message = str(excinfo.value)
    assert "original T4 submission" in message
    assert "must carry an original ('O')" in message
    # Backwards-compatible phrase preserved for existing callers/tests.
    assert "at least one amended" in message


def test_amended_slips_original_summary_rejected() -> None:
    with pytest.raises(T4XmlError, match=r"needs an amended"):
        T4XmlReturn(
            transmitter=_transmitter(),
            slips=[_slip(report_type_code="A")],
            summary=_summary(report_type_code="O"),
        )


def test_mixed_original_and_amended_slips_rejected() -> None:
    with pytest.raises(T4XmlError, match=r"must not mix"):
        T4XmlReturn(
            transmitter=_transmitter(),
            slips=[_slip(report_type_code="O"), _slip(report_type_code="A")],
            summary=_summary(report_type_code="A"),
        )
