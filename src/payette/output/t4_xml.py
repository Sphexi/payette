# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CRA T4 electronic-filing XML serialization.

Serializes a tax year's T4 return to the CRA information-return XML the operator
uploads via *Internet File Transfer* / *Web Forms*:
``Submission → T619 (transmitter) + Return → T4 (T4Slip* + T4Summary)``. Every
element name, nesting, and value format traces to the vendored CRA schema
(``T619_T4.xsd`` + ``complex.xsd`` + ``simple.xsd`` +
``t4.xsd``, edition 1.27 / 2027V2) — no invented tags. The generated
file is validated against that XSD in the test suite as an acceptance gate.
The app only writes the file; the operator uploads it — no submission,
no money movement.

Schema-faithful value discipline
--------------------------------
The Payette-owned value objects below enforce the schema's simple-type patterns
*at construction* (SIN ``\\d{1,9}``, payroll account ``\\d{9}RP\\d{4}``, contact
phone ``\\d{3}-\\d{4}``, amounts ``\\d+\\.\\d{2}`` and non-negative), so an
invalid figure fails loudly here rather than being rejected by the CRA. The CRA's
"remove all optional fields without values" rule is honoured: an optional amount
is emitted only when non-zero; the two schema-required amounts (box 24 EI
insurable, box 26 CPP pensionable) are always emitted, ``0.00`` when nil.

The SIN legitimately appears in the slip (box 12) — a T4 is one of the artifacts
it belongs on. Banking details never appear.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from payette.output.xml_common import (
    MAX_CHAR20,
    MAX_CHAR35,
    MAX_CHAR60,
    MAX_CHAR100,
    MAX_INITIAL,
    XmlSerializationError,
    amt_opt,
    build_address_block,
    build_name_lines,
    build_transmitter,
    check_report_type_consistency,
    fmt_amount,
    serialize_tree,
    sub,
    sub_opt,
    validate_amendment_note,
    validate_bn_rp,
    validate_slip_report_type,
    validate_summary_report_type,
    validate_text_length,
)

_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

# Simple-type patterns mirrored from the CRA schema (simple.xsd).
_SIN_RE = re.compile(r"^\d{9}$")
_BN_RP_RE = re.compile(r"^\d{9}RP\d{4}$")
_BN15_RE = re.compile(r"^\d{9}[A-Z]{2}\d{4}$")
_AREA_RE = re.compile(r"^\d{3}$")
_PHONE_RE = re.compile(r"^\d{3}-\d{4}$")
_SUBMREF_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")
# Box 50 — RPP/DPSP registration number, simple.xsd int7Type (\d{1,7}); the CRA
# issues exactly 7 digits, which Payette enforces.
_RPP_REG_RE = re.compile(r"^\d{7}$")


class T4XmlError(XmlSerializationError):
    """Base class for T4 XML serialization errors."""


def _fmt_amount(value: Decimal) -> str:
    """Format a T4 amount as the CRA ``decimalNType`` string (``123.45``).

    Thin wrapper over :func:`payette.output.xml_common.fmt_amount` that raises the
    T4-specific :class:`T4XmlError` on a negative amount (forbidden by the schema).
    """
    return fmt_amount(value, T4XmlError)


# ── Other Information (T4130 taxable benefits) ────────────────────────────────

# The maximum number of ``OtherInformation`` code/amount pairs one T4 slip may
# carry — ``OtherInformationType`` in the schema (t4.xsd) bounds the group
# at ``maxOccurs="6"``. Beyond this, the extra codes spill onto an additional slip
# (the ``sequence``-disambiguated overflow slip, reusing the multi-slip identity).
MAX_OTHER_INFORMATION_PER_SLIP = 6

# RC4120 Other Information code → the CRA T4 XML element name in the
# ``OtherInfoGroup`` choice (t4.xsd). Confirmed against the
# vendored schema and the RC4120 code list. Only codes Payette can emit
# are mapped; an unmapped code fails loudly at construction rather than producing
# an element the schema would reject.
# Codes 30/31/32/34/40 back the shipped taxable benefits (30 housing/board &
# lodging, 34 automobile) and their near neighbours, confirmed against RC4120 and
# t4.xsd. Codes 42/66/67 are among the representative Other Information codes
# and are mapped so the serializer can emit them (their t4.xsd
# element names are unambiguous); the benefit framework itself only produces
# 30 and 34. Extend this map (confirm code↔element against RC4120/t4.xsd) before
# emitting any further code — an unmapped code fails loudly at construction.
_OTHER_INFO_ELEMENT: dict[int, str] = {
    30: "hm_brd_lodg_amt",  # Board and lodging / housing
    31: "spcl_wrk_site_amt",  # Special work site
    32: "prscb_zn_trvl_amt",  # Travel in a prescribed zone
    34: "prsnl_vhcl_amt",  # Personal use of employer's automobile or motor vehicle
    40: "oth_tx_ben_amt",  # Other taxable allowances and benefits
    42: "empt_cmsn_amt",  # Employment commissions
    66: "elg_rtir_amt",  # Eligible retiring allowances
    67: "nelg_rtir_amt",  # Non-eligible retiring allowances
    # Self-employed fisher (box 29 code 17), RC4120 "Self-employed fishing income".
    78: "fish_gro_ern_amt",  # Fishers — gross income
    79: "fish_net_ptnr_amt",  # Fishers — net partnership amount (type-1 fisher)
    80: "fish_shr_prsn_amt",  # Fishers — shareperson amount (type-2 fisher)
    96: "elg_prsnl_spprt_wrkr_inc_amt",  # Eligible personal support worker income
}

# RC4120 Other Information code → operator/employee-facing label (facsimile T4 PDF
# and UI). Wording follows the RC4120 code list.
OTHER_INFORMATION_LABELS: dict[int, str] = {
    30: "Board and lodging",
    31: "Special work site",
    32: "Travel in a prescribed zone",
    34: "Personal use of employer's automobile or motor vehicle",
    40: "Other taxable allowances and benefits",
    42: "Employment commissions",
    66: "Eligible retiring allowances",
    67: "Non-eligible retiring allowances",
    78: "Fishers - Gross income",
    79: "Fishers - Net partnership amount",
    80: "Fishers - Shareperson amount",
    96: "Eligible personal support worker income",
}


class OtherInfo(BaseModel):
    """One ``OtherInformation`` code/amount pair on a T4 slip (RC4120). Frozen.

    Attributes:
        code: The RC4120 Other Information code (e.g. 30 housing/board & lodging,
            34 personal use of automobile); must map to a known ``t4.xsd``
            element.
        amount: The reported amount (``Decimal`` ≥ 0).
    """

    model_config = ConfigDict(frozen=True)

    code: int
    amount: Decimal

    @field_validator("code")
    @classmethod
    def _code_known(cls, value: int) -> int:
        if value not in _OTHER_INFO_ELEMENT:
            raise ValueError(
                f"Other Information code {value} has no CRA T4 XML element mapping; "
                "add it to _OTHER_INFO_ELEMENT (confirm against t4.xsd/RC4120) before emitting"
            )
        return value

    @field_validator("amount")
    @classmethod
    def _amount_non_negative(cls, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError("Other Information amount must not be negative")
        return value


def chunk_other_information(items: list[OtherInfo]) -> list[list[OtherInfo]]:
    """Split Other Information pairs into ≤6-code slip groups (T4 overflow rule).

    The CRA schema allows at most :data:`MAX_OTHER_INFORMATION_PER_SLIP` codes per
    slip and forbids a duplicate code on one slip. Amounts for a repeated code are
    first **summed** (one net pair per code), pairs are ordered by code for a
    stable output, and the result is chunked into groups of ≤6. The first group
    rides on the employee's primary slip; each further group spills to an
    additional (``sequence``-incremented) slip rather than dropping any code.

    Args:
        items: The Other Information pairs for one ``(employee, province)`` slip
            (codes may repeat; amounts are summed per code).

    Returns:
        A list of ≤6-item groups (empty list if ``items`` is empty).
    """
    summed: dict[int, Decimal] = {}
    for item in items:
        summed[item.code] = summed.get(item.code, Decimal("0")) + item.amount
    ordered = [OtherInfo(code=code, amount=summed[code]) for code in sorted(summed)]
    size = MAX_OTHER_INFORMATION_PER_SLIP
    return [ordered[i : i + size] for i in range(0, len(ordered), size)]


class T4XmlTransmitter(BaseModel):
    """The T619 transmitter record (complex.xsd TransmitterType).

    Payette self-files, so the transmitter identity is the employer's. Fields are
    validated to the schema's patterns at construction. Frozen.

    Attributes:
        account_bn15: Transmitter CRA account (BN15, ``\\d{9}[A-Z]{2}\\d{4}``).
        submission_ref: Submission reference id (≤8 alphanumeric, no punctuation).
        summary_count: Number of summary records in the submission (here 1).
        language: Language code, ``E`` or ``F``.
        name: Transmitter name (``l1_nm``), or ``None`` to omit.
        country_code: Transmitter country (3 alpha, e.g. ``CAN``).
        contact_name: Contact name.
        contact_area_code: Contact area code (3 numeric).
        contact_phone: Contact phone (``\\d{3}-\\d{4}``).
        contact_extension: Contact extension, or ``None`` to omit.
        contact_email: Contact email.
    """

    model_config = ConfigDict(frozen=True)

    account_bn15: str
    submission_ref: str
    summary_count: int
    language: str
    name: str | None
    country_code: str
    contact_name: str
    contact_area_code: str
    contact_phone: str
    contact_extension: str | None
    contact_email: str

    @field_validator("account_bn15")
    @classmethod
    def _bn15_valid(cls, value: str) -> str:
        if not _BN15_RE.match(value):
            raise ValueError(
                "transmitter account must be a 15-char BN15 (9 digits, 2 alpha, 4 digits)"
            )
        return value

    @field_validator("submission_ref")
    @classmethod
    def _ref_valid(cls, value: str) -> str:
        if not _SUBMREF_RE.match(value):
            raise ValueError("submission reference must be 1-8 alphanumeric characters")
        return value

    @field_validator("language")
    @classmethod
    def _lang_valid(cls, value: str) -> str:
        if value not in ("E", "F"):
            raise ValueError("language code must be 'E' or 'F'")
        return value

    @field_validator("country_code")
    @classmethod
    def _country_valid(cls, value: str) -> str:
        if not re.match(r"^[A-Za-z]{3}$", value):
            raise ValueError("country code must be 3 alphabetic characters")
        return value

    @field_validator("contact_area_code")
    @classmethod
    def _area_valid(cls, value: str) -> str:
        if not _AREA_RE.match(value):
            raise ValueError("contact area code must be 3 numeric digits")
        return value

    @field_validator("contact_phone")
    @classmethod
    def _phone_valid(cls, value: str) -> str:
        if not _PHONE_RE.match(value):
            raise ValueError("contact phone must be formatted NNN-NNNN")
        return value

    # Free-text length guards (schema maxLengths). The T619 transmitter name
    # (TransmitterName l1_nm, Line1Type) and contact name (TransmitterContactType
    # cntc_nm) are char35Type; the contact email (cntc_email_area) is char60Type.
    @field_validator("name")
    @classmethod
    def _name_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR35, "transmitter name (l1_nm)")

    @field_validator("contact_name")
    @classmethod
    def _contact_name_length(cls, value: str) -> str:
        validate_text_length(value, MAX_CHAR35, "transmitter contact name (cntc_nm)")
        return value

    @field_validator("contact_email")
    @classmethod
    def _contact_email_length(cls, value: str) -> str:
        validate_text_length(value, MAX_CHAR60, "transmitter contact email (cntc_email_area)")
        return value


class T4XmlSlip(BaseModel):
    """One ``T4Slip`` element's data (t4.xsd T4SlipType).

    Amounts are :class:`~decimal.Decimal` and non-negative; identity fields carry
    the SIN (box 12) and structured name/address. Frozen.

    Attributes:
        account_bn: Payroll account (box 54, ``\\d{9}RP\\d{4}``); equals the
            summary ``bn`` (schema keyref).
        surname: Employee surname (``snm``).
        given_name: Employee first name (``gvn_nm``), or ``None`` to omit.
        initial: Second-name initial (``init``), or ``None`` to omit.
        address_line1/2, city, province_code, country_code, postal_code: Address
            parts; any may be ``None`` to omit that sub-element.
        sin: Employee SIN, 9 digits (box 12).
        employee_number: Employee number (``empe_nbr``), or ``None`` to omit.
        cpp_exempt: Whether CPP/QPP-exempt the entire year (box 28).
        ei_exempt: Whether EI-exempt the entire year (box 28).
        employment_code: Box 29 employment code (11-17), or ``None`` to omit
            ``empt_cd`` (standard employment).
        report_type_code: ``rpt_tcd`` — ``"O"`` original, ``"A"`` amended, ``"C"``
            cancelled (t4.xsd slipDataType). Default ``"O"``.
        province_of_employment: Province of employment (box 10).
        rpp_dpsp_registration_number: 7-digit RPP/DPSP registration number (box
            50), or ``None`` to omit; required (guarded upstream) when box 20 or
            box 52 is present.
        box_14_employment_income .. box_52_pension_adjustment: The T4 amounts.
    """

    model_config = ConfigDict(frozen=True)

    account_bn: str
    surname: str
    given_name: str | None
    initial: str | None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province_code: str | None = None
    country_code: str | None = None
    postal_code: str | None = None
    sin: str
    employee_number: str | None
    cpp_exempt: bool = False
    ei_exempt: bool = False
    employment_code: int | None = None
    report_type_code: str = "O"
    province_of_employment: str
    dental_benefit_code: int
    rpp_dpsp_registration_number: str | None = None

    box_14_employment_income: Decimal = Decimal("0")
    box_16_employee_cpp: Decimal = Decimal("0")
    box_16a_employee_cpp2: Decimal = Decimal("0")
    # Quebec QPP (box 17 → qpp_cntrb_amt) and QPP2 (box 17A → qppe_cntrb_amt).
    # Mutually exclusive with box 16/16A per slip (guarded upstream).
    box_17_employee_qpp: Decimal = Decimal("0")
    box_17a_employee_qpp2: Decimal = Decimal("0")
    box_18_employee_ei: Decimal = Decimal("0")
    box_20_rpp: Decimal = Decimal("0")
    box_22_income_tax: Decimal = Decimal("0")
    box_24_ei_insurable: Decimal = Decimal("0")
    box_26_cpp_pensionable: Decimal = Decimal("0")
    box_44_union_dues: Decimal = Decimal("0")
    box_46_charitable_donations: Decimal = Decimal("0")
    # Quebec QPIP: box 55 premiums (prov_pip_amt) and box 56 insurable earnings
    # (prov_insu_ern_amt). Quebec-only (guarded upstream).
    box_55_qpip_premiums: Decimal = Decimal("0")
    box_56_qpip_insurable: Decimal = Decimal("0")
    box_52_pension_adjustment: Decimal = Decimal("0")

    # Taxable-benefit Other Information codes. At most 6 per slip
    # and no duplicate code (enforced below); overflow spills to another slip via
    # :func:`chunk_other_information` before construction.
    other_information: list[OtherInfo] = []

    @field_validator("other_information")
    @classmethod
    def _other_info_valid(cls, value: list[OtherInfo]) -> list[OtherInfo]:
        if len(value) > MAX_OTHER_INFORMATION_PER_SLIP:
            raise ValueError(
                f"a T4 slip carries at most {MAX_OTHER_INFORMATION_PER_SLIP} Other "
                f"Information codes ({len(value)} given); spill the rest to an overflow slip"
            )
        codes = [oi.code for oi in value]
        if len(codes) != len(set(codes)):
            raise ValueError("a T4 slip must not repeat an Other Information code")
        return value

    @field_validator("sin")
    @classmethod
    def _sin_valid(cls, value: str) -> str:
        if not _SIN_RE.match(value):
            # Message is value-free: reports only the shape, never the SIN.
            raise ValueError("SIN must be 9 numeric digits")
        return value

    @field_validator("rpp_dpsp_registration_number")
    @classmethod
    def _rpp_reg_valid(cls, value: str | None) -> str | None:
        if value is not None and not _RPP_REG_RE.match(value):
            raise ValueError("RPP/DPSP registration number (box 50) must be 7 digits")
        return value

    @field_validator("account_bn")
    @classmethod
    def _bn_valid(cls, value: str) -> str:
        return validate_bn_rp(value, label="payroll account", pattern=_BN_RP_RE)

    # Free-text length guards — schema maxLengths.
    # snm/gvn_nm are char100Type (NameType); init is char1Type; the address parts
    # addr_l1_txt/addr_l2_txt/cty_nm are char100Type (CanadaAddressType); empe_nbr
    # is char20Type. An over-long value would be rejected by the CRA at upload, so
    # it fails loudly here at construction (value-free messages).
    @field_validator("surname")
    @classmethod
    def _surname_length(cls, value: str) -> str:
        validate_text_length(value, MAX_CHAR100, "employee surname (snm)")
        return value

    @field_validator("given_name")
    @classmethod
    def _given_name_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "employee given name (gvn_nm)")

    @field_validator("initial")
    @classmethod
    def _initial_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_INITIAL, "employee initial (init)")

    @field_validator("address_line1", "address_line2", "city")
    @classmethod
    def _address_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "employee address field")

    @field_validator("employee_number")
    @classmethod
    def _employee_number_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR20, "employee number (empe_nbr)")

    @field_validator("dental_benefit_code")
    @classmethod
    def _dental_valid(cls, value: int) -> int:
        if value not in (1, 2, 3, 4, 5):
            raise ValueError("dental benefit code (box 45) must be 1-5")
        return value

    @field_validator("employment_code")
    @classmethod
    def _employment_code_valid(cls, value: int | None) -> int | None:
        # empt_cd is range11to17Type in t4.xsd; None omits the element.
        if value is not None and not 11 <= value <= 17:
            raise ValueError("employment code (box 29) must be 11-17")
        return value

    @field_validator("report_type_code")
    @classmethod
    def _report_type_valid(cls, value: str) -> str:
        # rpt_tcd on a slip is slipDataType (simple.xsd): O/A/C for a T4.
        return validate_slip_report_type(value)


# The T4XmlSlip monetary box fields, zeroed on an overflow continuation slip so a
# benefit's numbered-box amounts are reported once (on the primary slip) while the
# extra Other Information codes spill onto the continuation slip.
_T4XML_BOX_FIELDS: tuple[str, ...] = (
    "box_14_employment_income",
    "box_16_employee_cpp",
    "box_16a_employee_cpp2",
    "box_17_employee_qpp",
    "box_17a_employee_qpp2",
    "box_18_employee_ei",
    "box_20_rpp",
    "box_22_income_tax",
    "box_24_ei_insurable",
    "box_26_cpp_pensionable",
    "box_44_union_dues",
    "box_46_charitable_donations",
    "box_55_qpip_premiums",
    "box_56_qpip_insurable",
    "box_52_pension_adjustment",
)


def overflow_slip(primary: T4XmlSlip, other_information: list[OtherInfo]) -> T4XmlSlip:
    """Build an Other Information overflow (continuation) slip from a primary slip.

    Copies the primary slip's employee identity but **zeroes every numbered box**
    (the amounts are reported once, on the primary) and carries only the spilled
    ``other_information`` group. The box-50 RPP/DPSP registration number is dropped
    too (its box-20/52 trigger is zero here). Reuses the multi-slip ``sequence``
    identity conceptually — the continuation slip repeats name/SIN/province and
    differs only by its Other Information.

    Args:
        primary: The employee's primary slip (identity source).
        other_information: The overflow group (≤6 codes) for this continuation slip.

    Returns:
        A new :class:`T4XmlSlip` continuation slip.
    """
    zeroed = {field: Decimal("0") for field in _T4XML_BOX_FIELDS}
    return primary.model_copy(
        update={
            **zeroed,
            "rpp_dpsp_registration_number": None,
            "other_information": other_information,
        }
    )


class T4XmlSummary(BaseModel):
    """The ``T4Summary`` element's data (t4.xsd T4SummaryType).

    Frozen; amounts are non-negative :class:`~decimal.Decimal`.

    Attributes:
        account_bn: Payroll account (``bn``); equals every slip's account.
        employer_name_lines: Employer name lines (1-3; first is required).
        address_line1/2, city, province_code, country_code, postal_code: Employer
            address parts; any may be ``None`` to omit.
        contact_name, contact_area_code, contact_phone, contact_extension: Return
            contact.
        tax_year: Taxation year.
        slip_count: Total number of T4 slips filed.
        report_type_code: ``rpt_tcd`` — ``"O"`` original or ``"A"`` amended
            (t4.xsd otherDataType has no ``"C"``: a correction submission carries
            an *amended* summary even when its slips are cancelled). Default
            ``"O"``.
        amendment_note: The ``fileramendmentnote`` (char2000Type, 1-2000 chars) on
            an amended summary, or ``None`` to omit it.
        proprietor1_sin: The (first) proprietor's SIN (``PPRTR_SIN`` →
            ``pprtr_1_sin``, RC4120 / t4.xsd PropSinType) for an unincorporated
            employer, or ``None`` to omit the ``PPRTR_SIN`` group entirely. SIN is
            PII the Summary legitimately carries.
        proprietor2_sin: The second proprietor's SIN of a partnership
            (``pprtr_2_sin``), or ``None``. Only valid alongside ``proprietor1_sin``.
        total_employment_income .. employer_ei: The T4 total amounts.
        total_pension_adjustment: Summary ``tot_padj_amt`` (Σ box 52).
    """

    model_config = ConfigDict(frozen=True)

    account_bn: str
    employer_name_lines: list[str]
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province_code: str | None = None
    country_code: str | None = None
    postal_code: str | None = None
    contact_name: str
    contact_area_code: str
    contact_phone: str
    contact_extension: str | None
    tax_year: int
    slip_count: int
    report_type_code: str = "O"
    amendment_note: str | None = None
    # Proprietor SIN(s) — PPRTR_SIN (PropSinType). Omitted entirely
    # for an incorporated employer.
    proprietor1_sin: str | None = None
    proprietor2_sin: str | None = None

    total_employment_income: Decimal = Decimal("0")
    total_employee_cpp: Decimal = Decimal("0")
    total_employee_cpp2: Decimal = Decimal("0")
    total_employee_ei: Decimal = Decimal("0")
    total_rpp: Decimal = Decimal("0")
    total_income_tax: Decimal = Decimal("0")
    total_pension_adjustment: Decimal = Decimal("0")
    employer_cpp: Decimal = Decimal("0")
    employer_cpp2: Decimal = Decimal("0")
    employer_ei: Decimal = Decimal("0")

    @field_validator("account_bn")
    @classmethod
    def _bn_valid(cls, value: str) -> str:
        return validate_bn_rp(value, label="payroll account", pattern=_BN_RP_RE)

    @field_validator("employer_name_lines")
    @classmethod
    def _name_present(cls, value: list[str]) -> list[str]:
        if not value or not value[0].strip():
            raise ValueError("employer name (line 1) is required on the T4 Summary")
        # EMPR_NM l1_nm/l2_nm/l3_nm are char100Type (Line3Type). Reject an
        # over-long line here rather than at CRA upload (value-free).
        lines = value[:3]
        for line in lines:
            validate_text_length(line, MAX_CHAR100, "employer name line")
        return lines

    # Employer address parts (addr_l1_txt/addr_l2_txt/cty_nm) are char100Type
    # (CanadaAddressType); the return contact name (CNTC cntc_nm) is char100Type
    # (ContactType2). Fail loud on over-long free text.
    @field_validator("address_line1", "address_line2", "city")
    @classmethod
    def _address_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "employer address field")

    @field_validator("contact_name")
    @classmethod
    def _contact_name_length(cls, value: str) -> str:
        validate_text_length(value, MAX_CHAR100, "return contact name (cntc_nm)")
        return value

    @field_validator("report_type_code")
    @classmethod
    def _report_type_valid(cls, value: str) -> str:
        # rpt_tcd on the summary is otherDataType (simple.xsd): O or A only — the
        # summary is never "C" (cancelled slips ride an amended summary).
        return validate_summary_report_type(value)

    @field_validator("amendment_note")
    @classmethod
    def _amendment_note_valid(cls, value: str | None) -> str | None:
        # fileramendmentnote is char2000Type (1-2000 chars); a blank note is
        # dropped rather than emitted as an empty (schema-invalid) element.
        return validate_amendment_note(value)

    @field_validator("proprietor1_sin", "proprietor2_sin")
    @classmethod
    def _proprietor_sin_valid(cls, value: str | None) -> str | None:
        # pprtr_1_sin / pprtr_2_sin are sinType (\d{9}). Message is value-free:
        # reports only the shape, never the SIN.
        if value is None:
            return None
        if not _SIN_RE.match(value):
            raise ValueError("proprietor SIN must be 9 numeric digits")
        return value

    @model_validator(mode="after")
    def _proprietor2_needs_proprietor1(self) -> T4XmlSummary:
        # PropSinType: pprtr_2_sin is optional but only meaningful with pprtr_1_sin.
        if self.proprietor2_sin is not None and self.proprietor1_sin is None:
            raise ValueError("a second proprietor SIN requires the first proprietor SIN")
        return self


class T4XmlReturn(BaseModel):
    """A complete T4 submission: transmitter, slips, and summary. Frozen.

    A submission is either an **original** return (every slip ``rpt_tcd = "O"`` and
    the summary ``"O"``) or an **amendment** (every slip ``"A"``/``"C"`` and the
    summary ``"A"``). RC4120 forbids mixing original and amended/cancelled slips in
    one submission; :meth:`_no_mixed_report_types` enforces that at construction so
    a non-compliant file is never written.
    """

    model_config = ConfigDict(frozen=True)

    transmitter: T4XmlTransmitter
    slips: list[T4XmlSlip]
    summary: T4XmlSummary

    @model_validator(mode="after")
    def _no_mixed_report_types(self) -> T4XmlReturn:
        # The summary's report type must agree with its slips: an amended summary
        # ('A') carries only A/C slips; an original submission ('O' slips) carries
        # an 'O' summary. RC4120 forbids mixing original and amended/cancelled
        # slips in one file.
        check_report_type_consistency(
            {slip.report_type_code for slip in self.slips},
            self.summary.report_type_code,
            error_cls=T4XmlError,
            kind="T4",
            regulation="RC4120",
        )
        return self


def _amt_opt(parent: ET.Element, tag: str, value: Decimal) -> None:
    """Append a T4 amount element only when non-zero (optional-field omit rule)."""
    amt_opt(parent, tag, value, T4XmlError)


def _build_slip(parent: ET.Element, slip: T4XmlSlip) -> None:
    """Build one ``<T4Slip>`` element."""
    node = ET.SubElement(parent, "T4Slip")

    name = ET.SubElement(node, "EMPE_NM")
    sub(name, "snm", slip.surname)
    sub_opt(name, "gvn_nm", slip.given_name)
    sub_opt(name, "init", slip.initial)

    build_address_block(
        node,
        "EMPE_ADDR",
        line1=slip.address_line1,
        line2=slip.address_line2,
        city=slip.city,
        province_code=slip.province_code,
        country_code=slip.country_code,
        postal_code=slip.postal_code,
    )

    sub(node, "sin", slip.sin)
    sub_opt(node, "empe_nbr", slip.employee_number)
    sub(node, "bn", slip.account_bn)
    # Box 50 — RPP/DPSP registration number (schema order: after bn, before box 28).
    sub_opt(node, "rpp_dpsp_rgst_nbr", slip.rpp_dpsp_registration_number)
    sub(node, "cpp_qpp_xmpt_cd", "1" if slip.cpp_exempt else "0")
    sub(node, "ei_xmpt_cd", "1" if slip.ei_exempt else "0")
    # Box 29 — employment code (schema order: after the exempt codes, before
    # rpt_tcd). Emitted only for a special-worker category (RC4120).
    sub_opt(node, "empt_cd", str(slip.employment_code) if slip.employment_code else None)
    # rpt_tcd — O original / A amended / C cancelled.
    sub(node, "rpt_tcd", slip.report_type_code)
    sub(node, "empt_prov_cd", slip.province_of_employment)
    # Box 45 — employer-offered dental benefits (mandatory reporting, 2023+).
    sub(node, "empr_dntl_ben_rpt_cd", str(slip.dental_benefit_code))

    amt = ET.SubElement(node, "T4_AMT")
    _amt_opt(amt, "empt_incamt", slip.box_14_employment_income)
    _amt_opt(amt, "cpp_cntrb_amt", slip.box_16_employee_cpp)
    _amt_opt(amt, "cppe_cntrb_amt", slip.box_16a_employee_cpp2)
    # Quebec QPP (box 17) / QPP2 (box 17A) follow CPP/CPP2 in T4AmtType; both
    # optional and Quebec-only. CPP/QPP are mutually exclusive per
    # slip, so at most one of cpp_cntrb_amt / qpp_cntrb_amt is present.
    _amt_opt(amt, "qpp_cntrb_amt", slip.box_17_employee_qpp)
    _amt_opt(amt, "qppe_cntrb_amt", slip.box_17a_employee_qpp2)
    _amt_opt(amt, "empe_eip_amt", slip.box_18_employee_ei)
    _amt_opt(amt, "rpp_cntrb_amt", slip.box_20_rpp)
    _amt_opt(amt, "itx_ddct_amt", slip.box_22_income_tax)
    # Box 24 and box 26 are schema-required — always emitted (0.00 when nil).
    sub(amt, "ei_insu_ern_amt", _fmt_amount(slip.box_24_ei_insurable))
    sub(amt, "cpp_qpp_ern_amt", _fmt_amount(slip.box_26_cpp_pensionable))
    _amt_opt(amt, "unn_dues_amt", slip.box_44_union_dues)
    # Box 46 (charitable donations) and box 52 (pension adjustment) follow union
    # dues in T4AmtType; both optional (omitted when zero).
    _amt_opt(amt, "chrty_dons_amt", slip.box_46_charitable_donations)
    _amt_opt(amt, "padj_amt", slip.box_52_pension_adjustment)
    # Quebec QPIP: box 55 premiums (prov_pip_amt) and box 56 insurable earnings
    # (prov_insu_ern_amt) close out T4AmtType; both optional and Quebec-only.
    _amt_opt(amt, "prov_pip_amt", slip.box_55_qpip_premiums)
    _amt_opt(amt, "prov_insu_ern_amt", slip.box_56_qpip_insurable)

    # Other Information group (schema order: OTH_INFO follows T4_AMT). Emitted only
    # when the slip carries taxable-benefit codes; each code maps to its t4.xsd
    # element. ≤6 codes / no duplicate are guaranteed by the model.
    if slip.other_information:
        oth = ET.SubElement(node, "OTH_INFO")
        for info in slip.other_information:
            sub(oth, _OTHER_INFO_ELEMENT[info.code], _fmt_amount(info.amount))


def _build_summary(parent: ET.Element, summary: T4XmlSummary) -> None:
    """Build the ``<T4Summary>`` element."""
    node = ET.SubElement(parent, "T4Summary")
    sub(node, "bn", summary.account_bn)

    build_name_lines(node, "EMPR_NM", summary.employer_name_lines)

    build_address_block(
        node,
        "EMPR_ADDR",
        line1=summary.address_line1,
        line2=summary.address_line2,
        city=summary.city,
        province_code=summary.province_code,
        country_code=summary.country_code,
        postal_code=summary.postal_code,
    )

    cntc = ET.SubElement(node, "CNTC")
    sub(cntc, "cntc_nm", summary.contact_name)
    sub(cntc, "cntc_area_cd", summary.contact_area_code)
    sub(cntc, "cntc_phn_nbr", summary.contact_phone)
    sub_opt(cntc, "cntc_extn_nbr", summary.contact_extension)

    sub(node, "tx_yr", str(summary.tax_year))
    sub(node, "slp_cnt", str(summary.slip_count))
    # PPRTR_SIN — proprietor SIN(s) for an unincorporated employer.
    # Schema order (t4.xsd T4SummaryType): after slp_cnt, before rpt_tcd. Emitted
    # only when a proprietor SIN is present; pprtr_2_sin follows pprtr_1_sin
    # (PropSinType) and is optional.
    if summary.proprietor1_sin is not None:
        pprtr = ET.SubElement(node, "PPRTR_SIN")
        sub(pprtr, "pprtr_1_sin", summary.proprietor1_sin)
        sub_opt(pprtr, "pprtr_2_sin", summary.proprietor2_sin)
    # rpt_tcd — O original / A amended. Schema order: rpt_tcd, then
    # the optional amendment note, then the totals block.
    sub(node, "rpt_tcd", summary.report_type_code)
    sub_opt(node, "fileramendmentnote", summary.amendment_note)

    tamt = ET.SubElement(node, "T4_TAMT")
    _amt_opt(tamt, "tot_empt_incamt", summary.total_employment_income)
    _amt_opt(tamt, "tot_empe_cpp_amt", summary.total_employee_cpp)
    _amt_opt(tamt, "tot_empe_cppe_amt", summary.total_employee_cpp2)
    _amt_opt(tamt, "tot_empe_eip_amt", summary.total_employee_ei)
    _amt_opt(tamt, "tot_rpp_cntrb_amt", summary.total_rpp)
    _amt_opt(tamt, "tot_itx_ddct_amt", summary.total_income_tax)
    # Box 52 total (schema order: after income tax, before employer CPP).
    _amt_opt(tamt, "tot_padj_amt", summary.total_pension_adjustment)
    _amt_opt(tamt, "tot_empr_cpp_amt", summary.employer_cpp)
    _amt_opt(tamt, "tot_empr_cppe_amt", summary.employer_cpp2)
    _amt_opt(tamt, "tot_empr_eip_amt", summary.employer_ei)


def _build_root(return_data: T4XmlReturn) -> ET.Element:
    """Build the ``<Submission>`` root element for a T4 return.

    Raises:
        T4XmlError: If ``return_data`` has no slips (a submission needs ≥1 slip).
    """
    if not return_data.slips:
        raise T4XmlError("A T4 submission needs at least one slip")

    root = ET.Element("Submission")
    root.set("xmlns:xsi", _XSI_NS)
    build_transmitter(root, return_data.transmitter)

    return_el = ET.SubElement(root, "Return")
    t4 = ET.SubElement(return_el, "T4")
    for slip in return_data.slips:
        _build_slip(t4, slip)
    _build_summary(t4, return_data.summary)
    return root


def build_t4_xml(return_data: T4XmlReturn) -> ET.ElementTree:
    """Build the T4 submission XML tree.

    Args:
        return_data: The assembled, validated submission data.

    Returns:
        An :class:`xml.etree.ElementTree.ElementTree` rooted at ``<Submission>``.

    Raises:
        T4XmlError: If ``return_data`` has no slips (a submission needs ≥1 slip).
    """
    return ET.ElementTree(_build_root(return_data))


def t4_xml_string(return_data: T4XmlReturn) -> bytes:
    """Return the T4 submission serialized to UTF-8 XML bytes (with declaration)."""
    return serialize_tree(_build_root(return_data))


def render_t4_xml(return_data: T4XmlReturn, out_path: Path | str) -> Path:
    """Write the T4 submission XML to ``out_path`` and return the path.

    Args:
        return_data: The assembled, validated submission data.
        out_path: Destination ``.xml`` path (parent directory must exist).

    Returns:
        The written path.
    """
    target = Path(out_path)
    target.write_bytes(t4_xml_string(return_data))
    return target
