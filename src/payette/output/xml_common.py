# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Shared XML serialization plumbing for the CRA/RQ information-return writers.

The four information-return serializers — :mod:`payette.output.t4_xml`,
:mod:`payette.output.t4a_xml`, :mod:`payette.output.rl1_xml` and
:mod:`payette.output.roe_xml` — all build an :class:`xml.etree.ElementTree`
element tree from validated value objects and then indent/serialize it to UTF-8
bytes. This module holds the mechanics they share so each serializer keeps only
its own tag/box mapping (the tag names and their order stay in the
per-return module, never here):

* :func:`sub` / :func:`sub_opt` — append a child element (always / only when the
  text is non-empty), honouring the CRA "remove optional fields without values"
  rule.
* :func:`fmt_amount` / :func:`amt_opt` — format a :class:`~decimal.Decimal`
  monetary amount to the schema ``\\d+\\.\\d{2}`` string (two decimals,
  ``ROUND_HALF_UP``, no sign/grouping) and fail loudly on a negative value, which
  every schema forbids. The raised error class is caller-supplied so each module
  keeps its own error type.
* :func:`build_address_block` — the Canadian address element shared verbatim by
  the T4, T4A and RL-1 slips/summaries (only the wrapper tag differs).
* :func:`build_name_lines` — the ``l1_nm``/``l2_nm``/``l3_nm`` employer/payer
  name block (Line3Type) shared by the T4 and T4A summaries.
* :func:`serialize_tree` — the ``indent → tostring(xml_declaration)`` step.
* Shared construction-time validators (:func:`validate_slip_report_type`,
  :func:`validate_summary_report_type`, :func:`validate_amendment_note`,
  :func:`validate_bn_rp`) and :func:`check_report_type_consistency` for the
  amended/original submission rule.
* :func:`validate_text_length` and :data:`MAX_*` — schema ``maxLength`` guards for
  free-text name/address fields (see the constants for the XSD provenance).

No tag names or box mappings live here; those stay in the per-return modules so
each traces to its own schema.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

if TYPE_CHECKING:
    from payette.output.t4_xml import T4XmlTransmitter

_CENT = Decimal("0.01")


class XmlSerializationError(Exception):
    """Base class for information-return XML serialization errors.

    The per-return error classes (``T4XmlError``, ``RL1XmlError``, …) subclass
    this so a caller can catch any serialization failure uniformly while each
    module keeps its own specific type.
    """


# ── Schema maxLengths (simple.xsd, resolved via complex.xsd /
#    t4.xsd / t4a.xsd — see docstrings on the validators below) ────────────────

# char100Type (minLength 1, maxLength 100): snm/gvn_nm (NameType), addr_l1_txt/
# addr_l2_txt/cty_nm (CanadaAddressType), l1_nm/l2_nm/l3_nm (Line3Type),
# RCPNT_CORP_NM l1_nm (Line2Type), and the T4/T4A summary CNTC cntc_nm
# (ContactType2). simple.xsd:743-746.
MAX_CHAR100 = 100
# char1Type: the second-name initial (init) — NameType. simple.xsd char1Type is
# a single \p{L}; enforced here as maxLength 1.
MAX_INITIAL = 1
# char20Type (minLength 1, maxLength 20): empe_nbr / rcpnt_nbr (recipient's own
# reference number). simple.xsd:707-710.
MAX_CHAR20 = 20
# char35Type (minLength 1, maxLength 35): the T619 transmitter name (Line1Type
# l1_nm) and transmitter contact name (TransmitterContactType cntc_nm).
# simple.xsd:731-734.
MAX_CHAR35 = 35
# char60Type (minLength 1, maxLength 60): the T619 transmitter contact email
# (cntc_email_area). simple.xsd:737-740.
MAX_CHAR60 = 60
# char2000Type (minLength 1, maxLength 2000): fileramendmentnote. simple.xsd:755.
MAX_AMENDMENT_NOTE = 2000


def sub(parent: ET.Element, tag: str, text: str) -> ET.Element:
    """Append a child element carrying ``text`` to ``parent`` and return it."""
    child = ET.SubElement(parent, tag)
    child.text = text
    return child


def sub_opt(parent: ET.Element, tag: str, text: str | None) -> None:
    """Append a child element only when ``text`` is non-empty (omit-empties rule).

    A ``None`` or empty string is dropped, so an optional element is never emitted
    empty (schema-invalid). A non-empty string — including whitespace-only — is
    emitted verbatim, matching the four serializers' prior behaviour.
    """
    if text is not None and text != "":
        sub(parent, tag, text)


def fmt_amount(value: Decimal, error_cls: type[Exception] = XmlSerializationError) -> str:
    """Format a monetary amount as the schema ``\\d+\\.\\d{2}`` string (``123.45``).

    Two decimals, ``ROUND_HALF_UP``, a period separator, no grouping and no sign.

    Args:
        value: The amount to format.
        error_cls: The exception class raised on a negative amount, so each module
            fails loudly with its own error type.

    Raises:
        error_cls: If ``value`` is negative — every schema forbids negatives.
    """
    if value < 0:
        raise error_cls(f"a monetary amount is negative ({value}); negatives are not allowed")
    return str(value.quantize(_CENT, rounding=ROUND_HALF_UP))


def amt_opt(
    parent: ET.Element,
    tag: str,
    value: Decimal,
    error_cls: type[Exception] = XmlSerializationError,
) -> None:
    """Append an amount element only when non-zero (optional-field omit rule)."""
    if value != 0:
        sub(parent, tag, fmt_amount(value, error_cls))


def build_address_block(
    parent: ET.Element,
    tag: str,
    *,
    line1: str | None,
    line2: str | None,
    city: str | None,
    province_code: str | None,
    country_code: str | None,
    postal_code: str | None,
) -> ET.Element | None:
    """Build a Canadian address sub-element (CanadaAddressType) under ``parent``.

    Emits the wrapper ``tag`` element with ``addr_l1_txt``/``addr_l2_txt``/
    ``cty_nm``/``prov_cd``/``cntry_cd``/``pstl_cd`` children, each present only
    when set — the exact block shared verbatim by the T4/T4A/RL-1 slips and
    summaries (only the wrapper tag differs). The block is emitted only when at
    least one of the address parts (excluding ``country_code``, which never
    stands alone) is present; otherwise nothing is appended.

    Args:
        parent: The element to append the address block to.
        tag: The wrapper element name (e.g. ``EMPE_ADDR``, ``RCPNT_ADDR``).
        line1, line2, city, province_code, country_code, postal_code: The address
            parts; any may be ``None`` to omit that child.

    Returns:
        The created wrapper element, or ``None`` when no part was present.
    """
    if not any((line1, line2, city, province_code, postal_code)):
        return None
    addr = ET.SubElement(parent, tag)
    sub_opt(addr, "addr_l1_txt", line1)
    sub_opt(addr, "addr_l2_txt", line2)
    sub_opt(addr, "cty_nm", city)
    sub_opt(addr, "prov_cd", province_code)
    sub_opt(addr, "cntry_cd", country_code)
    sub_opt(addr, "pstl_cd", postal_code)
    return addr


def build_name_lines(parent: ET.Element, tag: str, lines: list[str]) -> ET.Element:
    """Build an employer/payer name block (Line3Type: ``l1_nm``/``l2_nm``/``l3_nm``).

    ``l1_nm`` is always emitted; the second and third lines are emitted only when
    present. Shared by the T4 (``EMPR_NM``) and T4A (``PAYR_NM``) summaries.

    Args:
        parent: The element to append the name block to.
        tag: The wrapper element name (``EMPR_NM`` / ``PAYR_NM``).
        lines: The name lines; ``lines[0]`` is required, up to two more optional.

    Returns:
        The created wrapper element.
    """
    name = ET.SubElement(parent, tag)
    sub(name, "l1_nm", lines[0])
    for subtag, line in zip(("l2_nm", "l3_nm"), lines[1:3], strict=False):
        sub_opt(name, subtag, line)
    return name


def build_transmitter(parent: ET.Element, tx: T4XmlTransmitter) -> ET.Element:
    """Build the ``<T619>`` transmitter element (complex.xsd TransmitterType).

    The T619 transmitter record is one shared complex type across CRA information
    returns, so this builder is used by both the T4 and T4A serializers (Payette
    self-files, so the transmitter identity is the employer's).

    Args:
        parent: The ``<Submission>`` root to append ``<T619>`` to.
        tx: The validated transmitter record.

    Returns:
        The created ``<T619>`` element.
    """
    t619 = ET.SubElement(parent, "T619")
    account = ET.SubElement(t619, "TransmitterAccountNumber")
    sub(account, "bn15", tx.account_bn15)
    sub(t619, "sbmt_ref_id", tx.submission_ref)
    sub(t619, "summ_cnt", str(tx.summary_count))
    sub(t619, "lang_cd", tx.language)
    if tx.name:
        name = ET.SubElement(t619, "TransmitterName")
        sub(name, "l1_nm", tx.name)
    sub(t619, "TransmitterCountryCode", tx.country_code)
    cntc = ET.SubElement(t619, "CNTC")
    sub(cntc, "cntc_nm", tx.contact_name)
    sub(cntc, "cntc_area_cd", tx.contact_area_code)
    sub(cntc, "cntc_phn_nbr", tx.contact_phone)
    sub_opt(cntc, "cntc_extn_nbr", tx.contact_extension)
    sub(cntc, "cntc_email_area", tx.contact_email)
    return t619


def serialize_tree(root: ET.Element, *, encoding: str = "UTF-8", space: str = "  ") -> bytes:
    """Indent ``root`` and serialize it to UTF-8 XML bytes with a declaration.

    Args:
        root: The built element tree root.
        encoding: The encoding name written into the XML declaration. Preserved
            verbatim (case included) so callers keep byte-identical output.
        space: The per-level indentation string (``xml.etree`` default two spaces).

    Returns:
        The serialized document as bytes, XML declaration first.
    """
    ET.indent(root, space=space)
    result = ET.tostring(root, encoding=encoding, xml_declaration=True)
    return bytes(result)


# ── Free-text length guards (schema maxLength; construction-time, fail-loud) ──


def validate_text_length(
    value: str | None,
    max_length: int,
    field_label: str,
) -> str | None:
    """Reject a free-text value that exceeds its schema ``maxLength`` (fail-loud).

    The CRA/RQ schemas bound every name/address free-text field (e.g.
    ``char100Type`` maxLength 100). An over-long value produces schema-invalid XML
    the CRA/RQ rejects at upload — long after the operator believes year-end is
    done — so it is rejected here at construction instead, consistent with how the
    identity/amount fields already fail loud.

    The error message names only the *field* and the limit, never the value, so
    PII (a surname, an address) never reaches a log or a dialog.

    Args:
        value: The text to check, or ``None`` (accepted — an omitted field).
        max_length: The schema ``maxLength`` for the field.
        field_label: A non-PII label for the field (e.g. ``"employee surname"``).

    Returns:
        ``value`` unchanged when within the limit.

    Raises:
        ValueError: If ``value`` is longer than ``max_length``.
    """
    if value is not None and len(value) > max_length:
        raise ValueError(f"{field_label} must be at most {max_length} characters")
    return value


# ── Shared construction-time value validators ────────────────────────────────


def validate_slip_report_type(value: str) -> str:
    """Validate a slip ``rpt_tcd`` (slipDataType): ``O``/``A``/``C``."""
    if value not in ("O", "A", "C"):
        raise ValueError("slip report type code (rpt_tcd) must be 'O', 'A', or 'C'")
    return value


def validate_summary_report_type(value: str) -> str:
    """Validate a summary ``rpt_tcd`` (otherDataType): ``O``/``A`` only (never ``C``)."""
    if value not in ("O", "A"):
        raise ValueError("summary report type code (rpt_tcd) must be 'O' or 'A'")
    return value


def validate_amendment_note(value: str | None) -> str | None:
    """Normalise/validate ``fileramendmentnote`` (char2000Type, 1-2000 chars).

    A blank note is dropped (returned as ``None``) rather than emitted as an empty,
    schema-invalid element; an over-long note fails loudly.
    """
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > MAX_AMENDMENT_NOTE:
        raise ValueError(
            f"amendment note (fileramendmentnote) must be at most {MAX_AMENDMENT_NOTE} characters"
        )
    return stripped


def validate_bn_rp(value: str, *, label: str, pattern: object) -> str:
    """Validate a 15-char BN with an RP program account (``\\d{9}RP\\d{4}``).

    Args:
        value: The account string.
        label: The account's noun for the message (``"payroll account"`` /
            ``"payer account"``), preserving each module's wording.
        pattern: The compiled ``re.Pattern`` to match against (owned by the caller
            so the regex source stays beside the module's other patterns).

    Raises:
        ValueError: If ``value`` does not match the RP-account pattern.
    """
    if not pattern.match(value):  # type: ignore[attr-defined]
        raise ValueError(f"{label} must be a 15-char BN with RP program (000000000RP0000)")
    return value


def check_report_type_consistency(
    slip_codes: set[str],
    summary_code: str,
    *,
    error_cls: type[Exception],
    kind: str,
    regulation: str,
) -> None:
    """Enforce the original-vs-amended submission rule (RC4120 / RC4157).

    A submission is either an **original** return (every slip ``rpt_tcd = "O"`` and
    the summary ``"O"``) or an **amendment** (every slip ``"A"``/``"C"`` and the
    summary ``"A"``); the two must not be mixed, and the summary's report type must
    agree with its slips. Raised at construction so a non-compliant file is never
    written.

    Args:
        slip_codes: The distinct slip ``rpt_tcd`` values in the submission.
        summary_code: The summary's ``rpt_tcd``.
        error_cls: The exception class to raise (each module's own type).
        kind: The return label for messages (``"T4"`` / ``"T4A"``).
        regulation: The citing guide (``"RC4120"`` / ``"RC4157"``).

    Raises:
        error_cls: If original and amended/cancelled slips are mixed, or the
            summary report type disagrees with the slips.
    """
    amended = slip_codes & {"A", "C"}
    if amended and "O" in slip_codes:
        raise error_cls(
            f"a {kind} submission must not mix original ('O') with amended/cancelled "
            f"('A'/'C') slips ({regulation}); file the amendment as its own submission"
        )
    if amended and summary_code != "A":
        raise error_cls(
            f"a submission with amended/cancelled {kind} slips needs an amended ('A') summary"
        )
    if not amended and summary_code != "O":
        # Guarded condition: every slip is original ('O') yet the summary is
        # amended ('A'). Describe that condition directly (an original submission
        # must carry an original summary); the converse rule is stated too.
        raise error_cls(
            f"an original {kind} submission (all slips 'O') must carry an original ('O') "
            "summary; an amended ('A') summary must carry at least one amended/cancelled slip"
        )
