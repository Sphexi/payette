# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""CRA T4A electronic-filing XML serialization.

Serializes a tax year's T4A return to the CRA information-return XML the operator
uploads via *Internet File Transfer*:
``Submission → T619 (transmitter) + Return → T4A (T4ASlip* + T4ASummary)``. Every
element name, nesting, and value format traces to the vendored CRA schema
(``T619_T4A.xsd`` + ``complex.xsd`` + ``simple.xsd`` +
``t4a.xsd``, edition 1.26) — no invented tags. The generated file is
validated against that XSD in the test suite as an acceptance gate. The
app only writes the file; the operator uploads it — no submission, no money
movement.

Structure parallels the T4 path (:mod:`payette.output.t4_xml`) and **reuses the
shared T619 transmitter** (``TransmitterType`` is one complex type across CRA
returns). The six numbered amount boxes map to ``T4aAmtType``:

* 016 pension/superannuation → ``pens_spran_amt``
* 018 lump-sum → ``lsp_amt``
* 020 self-employed commissions → ``self_empl_cmsn_amt``
* 022 income tax deducted → ``itx_ddct_amt``
* 024 annuities → ``annty_amt``
* 048 fees for services → ``fee_or_oth_srvc_amt``

Recipient identity: ``t4a.xsd`` marks **both** ``sin`` and ``rcpnt_bn`` mandatory
on a slip, but a recipient is either an individual (SIN) or a business (BN). The
provided identifier is emitted and the counterpart is filled with the CRA
all-zeros placeholder (``sin`` ``000000000`` / ``rcpnt_bn`` ``000000000RP0000``),
the only schema-valid choice for the inapplicable field. ⚠ The exact placeholder
convention is flagged to re-confirm against RC4157 before real filing.

The SIN legitimately appears on a T4A (box 012) — a T4A is one of the artifacts
it belongs on. Banking details never appear.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from payette.output.t4_xml import T4XmlError, T4XmlTransmitter
from payette.output.xml_common import (
    MAX_CHAR20,
    MAX_CHAR100,
    MAX_INITIAL,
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
_SIN_RE = re.compile(r"^\d{1,9}$")  # sinType \d{1,9}
_RCPNT_BN_RE = re.compile(r"^\d{9}[A-Za-z]{2}\d{4}$")  # bnType \d{9}\p{L}{2}\d{4}
_BN_RP_RE = re.compile(r"^\d{9}RP\d{4}$")  # bnRPType (payer account)

# CRA all-zeros placeholders for the schema-mandatory-but-inapplicable recipient
# identifier (an individual has no BN; a business has no SIN). ⚠ verify vs RC4157.
_PLACEHOLDER_SIN = "000000000"
_PLACEHOLDER_BN = "000000000RP0000"


class T4AXmlError(T4XmlError):
    """Base class for T4A XML serialization errors."""


def _fmt_amount(value: Decimal) -> str:
    """Format a T4A amount as the schema ``\\d+\\.\\d{2}`` string (``123.45``).

    Thin wrapper over :func:`payette.output.xml_common.fmt_amount` that raises the
    T4A-specific :class:`T4AXmlError` on a negative amount (forbidden by the schema).
    """
    return fmt_amount(value, T4AXmlError)


class T4AXmlSlip(BaseModel):
    """One ``T4ASlip`` element's data (t4a.xsd T4ASlipType).

    Amounts are non-negative :class:`~decimal.Decimal`. Exactly one recipient
    identifier is supplied; the counterpart is emitted as the CRA placeholder.
    Frozen.

    Attributes:
        account_bn: Payer payroll account (``bn``, ``\\d{9}RP\\d{4}``); equals the
            summary ``bn`` (schema keyref).
        surname: Individual recipient surname (``snm``), or ``None`` for a business.
        given_name: Individual given name (``gvn_nm``), or ``None``.
        initial: Individual second-name initial (``init``), or ``None``.
        business_name: Corporate name (``RCPNT_CORP_NM/l1_nm``), or ``None`` for an
            individual.
        recipient_sin: Individual recipient SIN (1-9 digits), or ``None`` for a
            business (then the placeholder SIN is emitted).
        recipient_bn: Business recipient 15-char BN, or ``None`` for an individual
            (then the placeholder BN is emitted).
        account_number: Recipient's own reference number (``rcpnt_nbr``), or ``None``.
        address_line1/2, city, province_code, country_code, postal_code: Recipient
            address parts; any may be ``None`` to omit.
        report_type_code: ``rpt_tcd`` — ``"O"``/``"A"``/``"C"``.
        box_016_pension .. box_048_fees_for_services: The six T4A amounts.
    """

    model_config = ConfigDict(frozen=True)

    account_bn: str
    surname: str | None = None
    given_name: str | None = None
    initial: str | None = None
    business_name: str | None = None
    recipient_sin: str | None = None
    recipient_bn: str | None = None
    account_number: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province_code: str | None = None
    country_code: str | None = None
    postal_code: str | None = None
    report_type_code: str = "O"

    box_016_pension: Decimal = Decimal("0")
    box_018_lump_sum: Decimal = Decimal("0")
    box_020_self_employed_commissions: Decimal = Decimal("0")
    box_022_income_tax: Decimal = Decimal("0")
    box_024_annuities: Decimal = Decimal("0")
    box_048_fees_for_services: Decimal = Decimal("0")

    @field_validator("account_bn")
    @classmethod
    def _account_valid(cls, value: str) -> str:
        return validate_bn_rp(value, label="payer account", pattern=_BN_RP_RE)

    @field_validator("recipient_sin")
    @classmethod
    def _sin_valid(cls, value: str | None) -> str | None:
        # Value-free message: reports only the shape, never the SIN.
        if value is not None and not _SIN_RE.match(value):
            raise ValueError("recipient SIN must be 1-9 numeric digits")
        return value

    @field_validator("recipient_bn")
    @classmethod
    def _bn_valid(cls, value: str | None) -> str | None:
        if value is not None and not _RCPNT_BN_RE.match(value):
            raise ValueError("recipient BN must be a 15-character BN (000000000AA0000)")
        return value

    @field_validator("report_type_code")
    @classmethod
    def _report_type_valid(cls, value: str) -> str:
        return validate_slip_report_type(value)

    # Free-text length guards — schema maxLengths.
    # snm/gvn_nm (NameType) and RCPNT_CORP_NM l1_nm (Line2Type) and the address
    # parts (CanadaAddressType) are char100Type; init is char1Type; rcpnt_nbr is
    # char20Type. Fail loud on over-long free text (value-free).
    @field_validator("surname")
    @classmethod
    def _surname_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "recipient surname (snm)")

    @field_validator("given_name")
    @classmethod
    def _given_name_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "recipient given name (gvn_nm)")

    @field_validator("initial")
    @classmethod
    def _initial_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_INITIAL, "recipient initial (init)")

    @field_validator("business_name")
    @classmethod
    def _business_name_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "recipient business name (l1_nm)")

    @field_validator("account_number")
    @classmethod
    def _account_number_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR20, "recipient number (rcpnt_nbr)")

    @field_validator("address_line1", "address_line2", "city")
    @classmethod
    def _address_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "recipient address field")


def _slip_amount_fields(slip: T4AXmlSlip) -> tuple[tuple[str, Decimal], ...]:
    """The ``(element, amount)`` pairs for a slip's ``T4A_AMT``, in schema order."""
    return (
        ("pens_spran_amt", slip.box_016_pension),
        ("lsp_amt", slip.box_018_lump_sum),
        ("self_empl_cmsn_amt", slip.box_020_self_employed_commissions),
        ("itx_ddct_amt", slip.box_022_income_tax),
        ("annty_amt", slip.box_024_annuities),
        ("fee_or_oth_srvc_amt", slip.box_048_fees_for_services),
    )


class T4AXmlSummary(BaseModel):
    """The ``T4ASummary`` element's data (t4a.xsd T4ASummaryType).

    Frozen; amounts are non-negative :class:`~decimal.Decimal`.

    Attributes:
        account_bn: Payer payroll account (``bn``); equals every slip's account.
        payer_name_lines: Payer name lines (1-3; first required).
        address_line1/2, city, province_code, country_code, postal_code: Payer
            address parts; any may be ``None``.
        contact_name, contact_area_code, contact_phone, contact_extension: Return
            contact (``CNTC``, ContactType2 — no email, unlike the T4 summary).
        tax_year: Taxation year.
        slip_count: Total number of T4A slips filed.
        report_type_code: ``rpt_tcd`` — ``"O"`` original or ``"A"`` amended.
        amendment_note: The ``fileramendmentnote`` on an amended summary, or ``None``.
        total_pension .. total_fees_for_services: The T4A totals.
    """

    model_config = ConfigDict(frozen=True)

    account_bn: str
    payer_name_lines: list[str]
    address_line1: str | None = None
    address_line2: str | None = None
    city: str | None = None
    province_code: str | None = None
    country_code: str | None = None
    postal_code: str | None = None
    contact_name: str
    contact_area_code: str
    contact_phone: str
    contact_extension: str | None = None
    tax_year: int
    slip_count: int
    report_type_code: str = "O"
    amendment_note: str | None = None

    total_pension: Decimal = Decimal("0")
    total_lump_sum: Decimal = Decimal("0")
    total_self_employed_commissions: Decimal = Decimal("0")
    total_annuities: Decimal = Decimal("0")
    total_income_tax: Decimal = Decimal("0")
    total_fees_for_services: Decimal = Decimal("0")

    @field_validator("account_bn")
    @classmethod
    def _account_valid(cls, value: str) -> str:
        return validate_bn_rp(value, label="payer account", pattern=_BN_RP_RE)

    @field_validator("payer_name_lines")
    @classmethod
    def _name_present(cls, value: list[str]) -> list[str]:
        if not value or not value[0].strip():
            raise ValueError("payer name (line 1) is required on the T4A Summary")
        # PAYR_NM l1_nm/l2_nm/l3_nm are char100Type (Line3Type). Fail loud on an
        # over-long line rather than at CRA upload (value-free).
        lines = value[:3]
        for line in lines:
            validate_text_length(line, MAX_CHAR100, "payer name line")
        return lines

    # Payer address parts (CanadaAddressType) and the CNTC contact name
    # (ContactType2 cntc_nm) are char100Type. Fail loud on over-long free text.
    @field_validator("address_line1", "address_line2", "city")
    @classmethod
    def _address_length(cls, value: str | None) -> str | None:
        return validate_text_length(value, MAX_CHAR100, "payer address field")

    @field_validator("contact_name")
    @classmethod
    def _contact_name_length(cls, value: str) -> str:
        validate_text_length(value, MAX_CHAR100, "return contact name (cntc_nm)")
        return value

    @field_validator("report_type_code")
    @classmethod
    def _report_type_valid(cls, value: str) -> str:
        # otherDataType on the summary: O or A only (never C).
        return validate_summary_report_type(value)

    @field_validator("amendment_note")
    @classmethod
    def _amendment_note_valid(cls, value: str | None) -> str | None:
        return validate_amendment_note(value)


class T4AXmlReturn(BaseModel):
    """A complete T4A submission: transmitter, slips, and summary. Frozen.

    A submission is either an **original** return (every slip ``rpt_tcd = "O"`` and
    the summary ``"O"``) or an **amendment** (every slip ``"A"``/``"C"`` and the
    summary ``"A"``). RC4157/RC4120 forbid mixing original and amended/cancelled
    slips in one submission; enforced at construction so a non-compliant file is
    never written.
    """

    model_config = ConfigDict(frozen=True)

    transmitter: T4XmlTransmitter
    slips: list[T4AXmlSlip]
    summary: T4AXmlSummary

    @model_validator(mode="after")
    def _no_mixed_report_types(self) -> T4AXmlReturn:
        # RC4157/RC4120: an original submission ('O' slips + 'O' summary) and an
        # amendment ('A'/'C' slips + 'A' summary) must not be mixed, and the summary
        # must agree with its slips. Enforced at construction.
        check_report_type_consistency(
            {slip.report_type_code for slip in self.slips},
            self.summary.report_type_code,
            error_cls=T4AXmlError,
            kind="T4A",
            regulation="RC4157",
        )
        return self


def _build_slip(parent: ET.Element, slip: T4AXmlSlip) -> None:
    """Build one ``<T4ASlip>`` element (t4a.xsd T4ASlipType; xsd:all order)."""
    node = ET.SubElement(parent, "T4ASlip")

    # RCPNT_NM (individual) — optional; emitted when a surname is present.
    if slip.surname:
        name = ET.SubElement(node, "RCPNT_NM")
        sub(name, "snm", slip.surname)
        sub_opt(name, "gvn_nm", slip.given_name)
        sub_opt(name, "init", slip.initial)

    # sin / rcpnt_bn are both schema-mandatory; emit the provided identifier and
    # the CRA all-zeros placeholder for the inapplicable counterpart.
    sub(node, "sin", slip.recipient_sin or _PLACEHOLDER_SIN)
    sub(node, "rcpnt_bn", slip.recipient_bn or _PLACEHOLDER_BN)

    # RCPNT_CORP_NM (business) — optional; emitted for a business recipient.
    if slip.business_name:
        corp = ET.SubElement(node, "RCPNT_CORP_NM")
        sub(corp, "l1_nm", slip.business_name)

    build_address_block(
        node,
        "RCPNT_ADDR",
        line1=slip.address_line1,
        line2=slip.address_line2,
        city=slip.city,
        province_code=slip.province_code,
        country_code=slip.country_code,
        postal_code=slip.postal_code,
    )

    sub_opt(node, "rcpnt_nbr", slip.account_number)
    sub(node, "bn", slip.account_bn)
    sub(node, "rpt_tcd", slip.report_type_code)

    # T4A_AMT — emitted only when at least one numbered box is non-zero; each
    # element is omitted when zero (CRA optional-field omit rule).
    amounts = [(tag, value) for tag, value in _slip_amount_fields(slip) if value != 0]
    if amounts:
        amt = ET.SubElement(node, "T4A_AMT")
        for tag, value in amounts:
            sub(amt, tag, _fmt_amount(value))


def _build_summary(parent: ET.Element, summary: T4AXmlSummary) -> None:
    """Build the ``<T4ASummary>`` element (t4a.xsd T4ASummaryType; xsd:all order)."""
    node = ET.SubElement(parent, "T4ASummary")
    sub(node, "bn", summary.account_bn)

    build_name_lines(node, "PAYR_NM", summary.payer_name_lines)

    build_address_block(
        node,
        "PAYR_ADDR",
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
    sub(node, "rpt_tcd", summary.report_type_code)
    sub_opt(node, "fileramendmentnote", summary.amendment_note)

    # T4A_TAMT — emit each total only when non-zero (optional-field omit rule).
    tamt = ET.SubElement(node, "T4A_TAMT")
    for tag, value in (
        ("tot_pens_spran_amt", summary.total_pension),
        ("tot_lsp_amt", summary.total_lump_sum),
        ("tot_self_cmsn_amt", summary.total_self_employed_commissions),
        ("tot_annty_incamt", summary.total_annuities),
        ("tot_itx_dedn_amt", summary.total_income_tax),
        ("rpt_tot_fee_srvc_amt", summary.total_fees_for_services),
    ):
        if value != 0:
            sub(tamt, tag, _fmt_amount(value))


def _build_root(return_data: T4AXmlReturn) -> ET.Element:
    """Build the ``<Submission>`` root element for a T4A return.

    Raises:
        T4AXmlError: If ``return_data`` has no slips (a submission needs ≥1 slip).
    """
    if not return_data.slips:
        raise T4AXmlError("A T4A submission needs at least one slip")

    root = ET.Element("Submission")
    root.set("xmlns:xsi", _XSI_NS)
    build_transmitter(root, return_data.transmitter)

    return_el = ET.SubElement(root, "Return")
    t4a = ET.SubElement(return_el, "T4A")
    for slip in return_data.slips:
        _build_slip(t4a, slip)
    _build_summary(t4a, return_data.summary)
    return root


def build_t4a_xml(return_data: T4AXmlReturn) -> ET.ElementTree:
    """Build the T4A submission XML tree."""
    return ET.ElementTree(_build_root(return_data))


def t4a_xml_string(return_data: T4AXmlReturn) -> bytes:
    """Return the T4A submission serialized to UTF-8 XML bytes (with declaration)."""
    return serialize_tree(_build_root(return_data))


def render_t4a_xml(return_data: T4AXmlReturn, out_path: Path | str) -> Path:
    """Write the T4A submission XML to ``out_path`` and return the path."""
    target = Path(out_path)
    target.write_bytes(t4a_xml_string(return_data))
    return target
