# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""ROE Web bulk payroll-extract XML serialization.

Serializes an assembled :class:`~payette.models.roe.RoeData` to the Service Canada
**ROE Web payroll-extract** XML — the bulk-upload file an employer submits through
ROE Web's *"Create ROEs from a file"* path (as opposed to keying the ROE into the
online form). A ROE is a Service Canada artifact, distinct from the CRA T4 XML.
The app only writes the file; the operator uploads it.

Schema provenance & the acceptance gate
---------------------------------------
The document structure follows Service Canada's **ROE Web User Requirements —
Appendix D** (*Bulk Transfer XML file layout*) and the *ROE Web payroll-extract
guide*: a single ``ROEHEADER`` root carrying the four file attributes
(``FileVersion``, ``SoftwareVendor``, ``ProductName``, ``ProductVersion``) and one
``ROE`` record per employee, whose children are the ``B``-numbered blocks (``B3``,
``B5``, ``B6``, ``B8``, ``B9`` …, ``B15C`` holding ``PP`` pay-period entries).

**The exact element/attribute names and the block-6 / block-16 code values are
PROVISIONAL until validated against the official Payroll-Extract XSD.** That
schema is distributed to registered ROE Web users (behind login) — it is not
freely downloadable. When an ``.xsd`` is available, the
test suite validates this serializer's output against it as the acceptance gate
(mirroring the CRA T4 XSD gate); the tag/code constants below are
centralised so that reconciliation is a one-place edit. Until then the generated
file is well-formed and structurally faithful to Appendix D but is **not** yet
XSD-verified — an open flag, like the bank CPA-005 field edits.

The SIN legitimately appears (block 8) — a ROE is one of the artifacts it belongs
on. Banking details never appear. Amounts are :class:`~decimal.Decimal`.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from xml.etree import ElementTree as ET

from payette.models.roe import RoeData, sat_reason_code
from payette.output.xml_common import (
    XmlSerializationError,
    fmt_amount,
    serialize_tree,
    sub,
    sub_opt,
)

_CENT = Decimal("0.01")

# File-level attributes on the ROEHEADER root (Appendix D). ``FileVersion`` is the
# payroll-extract XML version; the vendor/product identify the generating software.
_FILE_VERSION = "2.0"
_SOFTWARE_VENDOR = "Payette"
_PRODUCT_NAME = "Payette"
_PRODUCT_VERSION = "1.0"

# PROVISIONAL block-6 pay-period-type codes (reconcile against the vendored XSD).
# Keyed by the :data:`~payette.models.roe.ROE_PAY_PERIOD_TYPES` label.
_PAY_PERIOD_TYPE_CODE = {
    "Weekly": "W",
    "Biweekly": "B",
    "Semi-monthly": "S",
    "Monthly": "M",
}


class RoeXmlError(XmlSerializationError):
    """Base class for ROE XML serialization errors."""


def _fmt_amount(value: Decimal) -> str:
    """Format a ROE amount as ``123.45`` (two decimals, no sign/grouping).

    Thin wrapper over :func:`payette.output.xml_common.fmt_amount` that raises the
    ROE-specific :class:`RoeXmlError` on a negative amount (a ROE reports no
    negative insurable earnings).
    """
    return fmt_amount(value, RoeXmlError)


def _fmt_hours(value: Decimal) -> str:
    """Format an insurable-hours quantity as a two-decimal string."""
    if value < 0:
        raise RoeXmlError("A ROE insurable-hours value is negative")
    return str(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def _fmt_date(value: date) -> str:
    """Format a date as ISO ``YYYY-MM-DD``."""
    return value.isoformat()


def _build_record(roe: RoeData) -> ET.Element:
    """Build one ``ROE`` record element from an assembled ROE."""
    record = ET.Element("ROE")

    sub_opt(record, "B3", roe.payroll_reference)
    sub_opt(record, "B5", roe.payroll_account)

    period_code = _PAY_PERIOD_TYPE_CODE.get(roe.pay_period_type)
    if period_code is None:  # pragma: no cover - pay_period_type is validated upstream
        raise RoeXmlError(f"No ROE pay-period-type code for {roe.pay_period_type!r}")
    sub(record, "B6", period_code)

    sub(record, "B8", roe.employee_sin)

    employee = ET.SubElement(record, "B9")
    sub(employee, "FirstName", roe.employee_first_name)
    sub_opt(employee, "MiddleName", roe.employee_middle_name)
    sub(employee, "LastName", roe.employee_last_name)
    sub_opt(employee, "Address", roe.employee_address)

    sub(record, "B10", _fmt_date(roe.first_day_worked))
    sub(record, "B11", _fmt_date(roe.last_day_paid))
    sub(record, "B12", _fmt_date(roe.final_pay_period_end))
    sub_opt(record, "B13", roe.occupation)
    if roe.expected_recall_date is not None:
        sub(record, "B14", _fmt_date(roe.expected_recall_date))

    sub(record, "B15A", _fmt_hours(roe.total_insurable_hours))
    sub(record, "B15B", _fmt_amount(roe.total_insurable_earnings))

    periods = ET.SubElement(record, "B15C")
    for period in roe.pay_periods:
        entry = ET.SubElement(periods, "PP")
        sub(entry, "PPNumber", str(period.period_number))
        sub(entry, "Amount", _fmt_amount(period.insurable_earnings))

    sub(record, "B16", sat_reason_code(roe.reason_code))

    if roe.vacation_pay is not None:
        sub(record, "B17A", _fmt_amount(roe.vacation_pay))
    if roe.stat_holiday_pay is not None:
        sub(record, "B17B", _fmt_amount(roe.stat_holiday_pay))
    if roe.other_monies is not None:
        sub(record, "B17C", _fmt_amount(roe.other_monies))

    sub_opt(record, "B18", roe.comment)
    sub(record, "B20", roe.language)
    sub_opt(record, "B21", roe.issuer_phone)
    sub_opt(record, "B22", roe.issuer_name)
    sub_opt(record, "B1", roe.serial_number)
    return record


def _build_root(roe: RoeData) -> ET.Element:
    """Build the ``ROEHEADER`` root element carrying one ROE record."""
    root = ET.Element(
        "ROEHEADER",
        {
            "FileVersion": _FILE_VERSION,
            "SoftwareVendor": _SOFTWARE_VENDOR,
            "ProductName": _PRODUCT_NAME,
            "ProductVersion": _PRODUCT_VERSION,
        },
    )
    root.append(_build_record(roe))
    return root


def build_roe_xml(roe: RoeData) -> ET.ElementTree:
    """Build the ROE Web payroll-extract XML tree for a single ROE.

    Args:
        roe: The assembled, validated ROE.

    Returns:
        An :class:`xml.etree.ElementTree.ElementTree` rooted at ``ROEHEADER``.
    """
    return ET.ElementTree(_build_root(roe))


def roe_xml_string(roe: RoeData) -> bytes:
    """Serialize a ROE to indented UTF-8 XML bytes with a declaration.

    The XML declaration is the first line with no preceding whitespace, as ROE Web
    requires. The declaration keeps the lower-case ``utf-8`` label ROE Web emits.
    """
    return serialize_tree(_build_root(roe), encoding="utf-8")


def render_roe_xml(roe: RoeData, out_path: Path | str) -> Path:
    """Serialize a ROE to the payroll-extract XML file.

    Args:
        roe: The assembled, validated ROE.
        out_path: Destination XML path (parent directory must exist).

    Returns:
        The written XML path.
    """
    target = Path(out_path)
    target.write_bytes(roe_xml_string(roe))
    return target
