# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Year-end T4A slip and Summary CRUD, assembly, and filing.

A **T4A recipient is not a payroll employee** — it is a pensioner or self-employed
payee (fees for services / self-employed commissions). There is no engine and no
pay-run aggregation here: each :class:`~payette.models.t4a.T4ASlip` is
operator-entered and transcribed as filed. This service owns the raw
parameterized SQL for the ``t4a_slip`` table and assembles the renderable value
objects and the CRA filing XML.

The six numbered amount boxes trace to ``t4a.xsd`` / RC4157: 016
pension, 018 lump-sum, 020 self-employed commissions, 022 income tax, 024
annuities, 048 fees for services. The payer identity (name, RP account, contact)
comes from the employer profile and is validated to the CRA shapes when filing —
the same helpers the T4 path uses, so a data problem is reported against the
employer profile. The app writes the file; the operator uploads it.

SIN/BN are sensitive PII and never logged.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from payette.db import connect, execute, fetch_all, fetch_one
from payette.formatting import format_sin
from payette.logging import get_logger
from payette.models.t4a import (
    RECIPIENT_BUSINESS,
    T4A_SLIP_BOX_FIELDS,
    T4ASlip,
    T4ASummary,
)
from payette.output.t4a import (
    T4ASlipData,
    T4ASummaryData,
    render_t4a_slips,
    render_t4a_summary,
)
from payette.output.t4a_xml import (
    T4AXmlReturn,
    T4AXmlSlip,
    T4AXmlSummary,
    render_t4a_xml,
)
from payette.services.employer_service import get_employer
from payette.services.yearend import (
    MissingT4FilingInfoError,
    NoEmployerProfileError,
    NoSlipsError,
    YearEndServiceError,
    _address_prov,
    _country_code3,
    _employer_display,
    _filing_transmitter,
)

_logger = get_logger("payette.services.yearend_t4a")


class T4ANoAmountError(YearEndServiceError):
    """Raised when a T4A slip reports no amount in any numbered box.

    A T4A with all six boxes zero reports nothing — refuse rather than store or
    file an empty slip (a refuse-to-file guard on the T4A-mandatory data).
    Names the recipient's display name only, never a SIN.
    """


# The ``t4a_slip`` projection matching :meth:`T4ASlip.from_row`. Columns match the
# model field names one-for-one so the round-trip never drifts.
_T4A_SLIP_COLUMNS = (
    "id, tax_year, recipient_type, recipient_last_name, recipient_first_name, "
    "recipient_initial, recipient_business_name, recipient_sin, recipient_bn, "
    "recipient_account_number, address_line1, address_line2, city, province, "
    "postal_code, country, " + ", ".join(T4A_SLIP_BOX_FIELDS) + ", "
    "report_type_code, amendment_note"
)

# The writable columns (everything except the autoincrement ``id``), in a fixed
# order shared by insert and update so the two never drift.
_T4A_WRITABLE_COLUMNS: tuple[str, ...] = (
    "tax_year",
    "recipient_type",
    "recipient_last_name",
    "recipient_first_name",
    "recipient_initial",
    "recipient_business_name",
    "recipient_sin",
    "recipient_bn",
    "recipient_account_number",
    "address_line1",
    "address_line2",
    "city",
    "province",
    "postal_code",
    "country",
    *T4A_SLIP_BOX_FIELDS,
    "report_type_code",
    "amendment_note",
)


def _slip_has_amount(slip: T4ASlip) -> bool:
    """Whether the slip reports a non-zero amount in any numbered box."""
    return any(getattr(slip, field) != 0 for field in T4A_SLIP_BOX_FIELDS)


def _guard_slip_has_amount(slip: T4ASlip) -> None:
    """Refuse a T4A slip that reports nothing (a refuse-to-file guard)."""
    if not _slip_has_amount(slip):
        raise T4ANoAmountError(
            f"T4A slip for {slip.recipient_display_name} reports no amount in any box "
            "(016/018/020/022/024/048); enter at least one amount before saving or filing"
        )


def _row_values(slip: T4ASlip) -> list[object]:
    """The writable-column values for ``slip``, money as canonical TEXT."""
    values: list[object] = []
    for column in _T4A_WRITABLE_COLUMNS:
        value = getattr(slip, column)
        values.append(str(value) if isinstance(value, Decimal) else value)
    return values


def create_t4a_slip(slip: T4ASlip, *, db_path: Path | str | None = None) -> int:
    """Insert a new operator-entered T4A slip and return its id.

    Validates the slip carries at least one amount (:class:`T4ANoAmountError`);
    the recipient-identity rules are enforced by the model at construction.

    Args:
        slip: The T4A slip to store (``id`` ignored).
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The new row's primary key.
    """
    _guard_slip_has_amount(slip)
    columns = ", ".join(_T4A_WRITABLE_COLUMNS)
    placeholders = ", ".join("?" for _ in _T4A_WRITABLE_COLUMNS)
    with connect(db_path) as conn:
        cursor = execute(
            conn,
            f"INSERT INTO t4a_slip ({columns}) VALUES ({placeholders})",
            _row_values(slip),
        )
        new_id = int(cursor.lastrowid or 0)
    _logger.info("t4a_slip_created", tax_year=slip.tax_year, slip_id=new_id)
    return new_id


def update_t4a_slip(slip_id: int, slip: T4ASlip, *, db_path: Path | str | None = None) -> None:
    """Update an existing T4A slip in place.

    Args:
        slip_id: The primary key of the slip to update.
        slip: The new slip values.
        db_path: Optional database target. Defaults to the configured database.

    Raises:
        NoSlipsError: If no T4A slip has ``slip_id``.
        T4ANoAmountError: If the slip reports no amount.
    """
    _guard_slip_has_amount(slip)
    assignments = ", ".join(f"{column} = ?" for column in _T4A_WRITABLE_COLUMNS)
    with connect(db_path) as conn:
        cursor = execute(
            conn,
            f"UPDATE t4a_slip SET {assignments} WHERE id = ?",
            [*_row_values(slip), slip_id],
        )
        if cursor.rowcount == 0:
            raise NoSlipsError(f"No T4A slip with id {slip_id}")
    _logger.info("t4a_slip_updated", slip_id=slip_id)


def delete_t4a_slip(slip_id: int, *, db_path: Path | str | None = None) -> None:
    """Delete a T4A slip by id.

    Raises:
        NoSlipsError: If no T4A slip has ``slip_id``.
    """
    with connect(db_path) as conn:
        cursor = execute(conn, "DELETE FROM t4a_slip WHERE id = ?", [slip_id])
        if cursor.rowcount == 0:
            raise NoSlipsError(f"No T4A slip with id {slip_id}")
    _logger.info("t4a_slip_deleted", slip_id=slip_id)


def get_t4a_slip(slip_id: int, *, db_path: Path | str | None = None) -> T4ASlip | None:
    """Return one T4A slip by id, or ``None`` if it does not exist."""
    with connect(db_path) as conn:
        row = fetch_one(conn, f"SELECT {_T4A_SLIP_COLUMNS} FROM t4a_slip WHERE id = ?", (slip_id,))
    return T4ASlip.from_row(row) if row is not None else None


def list_t4a_slips(tax_year: int, *, db_path: Path | str | None = None) -> list[T4ASlip]:
    """Return the stored T4A slips for ``tax_year``, ordered by id.

    Args:
        tax_year: The calendar tax year.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The stored :class:`~payette.models.t4a.T4ASlip` rows (empty if none).
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {_T4A_SLIP_COLUMNS} FROM t4a_slip WHERE tax_year = ? ORDER BY id ASC",
            (tax_year,),
        )
    return [T4ASlip.from_row(row) for row in rows]


def compute_t4a_summary(tax_year: int, *, db_path: Path | str | None = None) -> T4ASummary:
    """Total the year's stored T4A slips into a :class:`T4ASummary` (reconciliation)."""
    return T4ASummary.from_slips(tax_year, list_t4a_slips(tax_year, db_path=db_path))


# ── Output assembly (DB → renderable value objects) ──────────────────────────


_REPORT_TYPE_LABELS = {"O": "O — original", "A": "A — amended", "C": "C — cancelled"}


def _recipient_address(slip: T4ASlip) -> list[str]:
    """Return a recipient's address display lines, omitting empty parts."""
    lines: list[str] = []
    if slip.address_line1:
        lines.append(slip.address_line1)
    if slip.address_line2:
        lines.append(slip.address_line2)
    city_line = ", ".join(part for part in (slip.city, slip.province) if part)
    if slip.postal_code:
        city_line = f"{city_line}  {slip.postal_code}".strip()
    if city_line:
        lines.append(city_line)
    if slip.country and slip.country.upper() != "CA":
        lines.append(slip.country)
    return lines


def _slip_data(
    slip: T4ASlip, payer_name: str, payer_account: str | None, payer_address: list[str]
) -> T4ASlipData:
    """Build the renderable slip data for one stored T4A slip."""
    if slip.recipient_type == RECIPIENT_BUSINESS:
        identifier_label = "Business number"
        identifier = slip.recipient_bn or ""
    else:
        identifier_label = "SIN (box 012)"
        identifier = format_sin(slip.recipient_sin or "")
    return T4ASlipData(
        tax_year=slip.tax_year,
        payer_name=payer_name,
        payer_account=payer_account,
        payer_address_lines=payer_address,
        recipient_name=slip.recipient_display_name,
        recipient_identifier_label=identifier_label,
        recipient_identifier=identifier,
        recipient_address_lines=_recipient_address(slip),
        report_type_label=_REPORT_TYPE_LABELS.get(slip.report_type_code, slip.report_type_code),
        box_016_pension=slip.box_016_pension,
        box_018_lump_sum=slip.box_018_lump_sum,
        box_020_self_employed_commissions=slip.box_020_self_employed_commissions,
        box_022_income_tax=slip.box_022_income_tax,
        box_024_annuities=slip.box_024_annuities,
        box_048_fees_for_services=slip.box_048_fees_for_services,
    )


def assemble_t4a_documents(
    tax_year: int, *, db_path: Path | str | None = None
) -> tuple[list[T4ASlipData], T4ASummaryData]:
    """Build the renderable T4A slip/summary data for a year.

    Args:
        tax_year: The calendar tax year.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        A ``(slip_data, summary_data)`` tuple.

    Raises:
        NoEmployerProfileError: If the employer (payer) profile is not saved.
        NoSlipsError: If the year has no stored T4A slips.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError("Save the employer profile before generating T4A documents")
    slips = list_t4a_slips(tax_year, db_path=db_path)
    if not slips:
        raise NoSlipsError(f"No T4A slips entered for {tax_year}; there is nothing to generate")

    payer_name, payer_account, payer_address = _employer_display(employer)
    slip_data = [_slip_data(slip, payer_name, payer_account, payer_address) for slip in slips]
    summary = T4ASummary.from_slips(tax_year, slips)
    summary_data = T4ASummaryData(
        tax_year=tax_year,
        payer_name=payer_name,
        payer_account=payer_account,
        payer_address_lines=payer_address,
        slip_count=summary.slip_count,
        total_pension=summary.total_pension,
        total_lump_sum=summary.total_lump_sum,
        total_self_employed_commissions=summary.total_self_employed_commissions,
        total_annuities=summary.total_annuities,
        total_income_tax=summary.total_income_tax,
        total_fees_for_services=summary.total_fees_for_services,
    )
    return slip_data, summary_data


def generate_t4a_slips_pdf(
    tax_year: int, out_path: Path | str, *, db_path: Path | str | None = None
) -> Path:
    """Assemble and render a year's T4A slips to one PDF. Runs on a worker."""
    slip_data, _ = assemble_t4a_documents(tax_year, db_path=db_path)
    path = render_t4a_slips(slip_data, out_path)
    _logger.info("t4a_slips_pdf_generated", tax_year=tax_year, slip_count=len(slip_data))
    return path


def generate_t4a_summary_pdf(
    tax_year: int, out_path: Path | str, *, db_path: Path | str | None = None
) -> Path:
    """Assemble and render a year's T4A Summary to a PDF. Runs on a worker."""
    _, summary_data = assemble_t4a_documents(tax_year, db_path=db_path)
    path = render_t4a_summary(summary_data, out_path)
    _logger.info("t4a_summary_pdf_generated", tax_year=tax_year)
    return path


# ── CRA T4A XML filing return ─────────────────────────────────────────────────


def _xml_slip(slip: T4ASlip, account_bn: str) -> T4AXmlSlip:
    """Build the ``T4ASlip`` XML value object from a stored slip, applying guards."""
    _guard_slip_has_amount(slip)
    is_business = slip.recipient_type == RECIPIENT_BUSINESS
    return T4AXmlSlip(
        account_bn=account_bn,
        surname=None if is_business else slip.recipient_last_name,
        given_name=None if is_business else slip.recipient_first_name,
        initial=None if is_business else slip.recipient_initial,
        business_name=slip.recipient_business_name if is_business else None,
        recipient_sin=None if is_business else slip.recipient_sin,
        recipient_bn=slip.recipient_bn if is_business else None,
        account_number=slip.recipient_account_number,
        address_line1=slip.address_line1,
        address_line2=slip.address_line2,
        city=slip.city,
        province_code=_address_prov(slip.province),
        country_code=_country_code3(slip.country),
        postal_code=slip.postal_code,
        report_type_code=slip.report_type_code,
        box_016_pension=slip.box_016_pension,
        box_018_lump_sum=slip.box_018_lump_sum,
        box_020_self_employed_commissions=slip.box_020_self_employed_commissions,
        box_022_income_tax=slip.box_022_income_tax,
        box_024_annuities=slip.box_024_annuities,
        box_048_fees_for_services=slip.box_048_fees_for_services,
    )


def assemble_t4a_xml(
    tax_year: int,
    *,
    language: str = "E",
    submission_ref: str | None = None,
    db_path: Path | str | None = None,
) -> T4AXmlReturn:
    """Assemble the year's CRA T4A filing return.

    Builds the validated :class:`~payette.output.t4a_xml.T4AXmlReturn` — the shared
    T619 transmitter (from the employer/payer identity), one ``T4ASlip`` per stored
    slip, and the ``T4ASummary``. The payer's RP account and contact name/phone are
    validated to the CRA shapes here so a data problem is reported against the
    employer profile.

    Args:
        tax_year: The calendar tax year.
        language: Filing language code, ``"E"`` or ``"F"``.
        submission_ref: Optional submission reference (≤8 alphanumeric); a stable
            default of ``T4A<year>`` is used when omitted.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The assembled :class:`~payette.output.t4a_xml.T4AXmlReturn`.

    Raises:
        NoEmployerProfileError: If the employer (payer) profile is not saved.
        NoSlipsError: If the year has no stored T4A slips.
        MissingT4FilingInfoError: If a required payer filing field is missing/malformed.
        T4ANoAmountError: If any slip reports no amount.
    """
    employer = get_employer(db_path=db_path)
    if employer is None:
        raise NoEmployerProfileError("Save the employer profile before generating the T4A XML")
    slips = list_t4a_slips(tax_year, db_path=db_path)
    if not slips:
        raise NoSlipsError(f"No T4A slips entered for {tax_year}; there is no T4A return to file")

    transmitter, account_bn, payer_name, contact_name, area_code, phone = _filing_transmitter(
        employer,
        tax_year=tax_year,
        language=language,
        submission_ref=submission_ref or f"T4A{tax_year}",
    )
    xml_slips = [_xml_slip(slip, account_bn) for slip in slips]

    summary = T4ASummary.from_slips(tax_year, slips)
    # The summary's report type follows its slips: 'A' if any slip is amended/
    # cancelled, else 'O' (the no-mixing rule is enforced by T4AXmlReturn).
    summary_report_type = "A" if any(s.report_type_code in ("A", "C") for s in slips) else "O"
    xml_summary = T4AXmlSummary(
        account_bn=account_bn,
        payer_name_lines=[payer_name[:100]],
        address_line1=employer.address_line1,
        address_line2=employer.address_line2,
        city=employer.city,
        province_code=_address_prov(employer.province),
        country_code=_country_code3(employer.country),
        postal_code=employer.postal_code,
        contact_name=contact_name[:100],
        contact_area_code=area_code,
        contact_phone=phone,
        contact_extension=None,
        tax_year=tax_year,
        slip_count=summary.slip_count,
        report_type_code=summary_report_type,
        total_pension=summary.total_pension,
        total_lump_sum=summary.total_lump_sum,
        total_self_employed_commissions=summary.total_self_employed_commissions,
        total_annuities=summary.total_annuities,
        total_income_tax=summary.total_income_tax,
        total_fees_for_services=summary.total_fees_for_services,
    )
    return T4AXmlReturn(transmitter=transmitter, slips=xml_slips, summary=xml_summary)


def generate_t4a_xml(
    tax_year: int,
    out_path: Path | str,
    *,
    language: str = "E",
    submission_ref: str | None = None,
    db_path: Path | str | None = None,
) -> Path:
    """Assemble and write a year's CRA T4A filing XML. Runs on a worker."""
    return_data = assemble_t4a_xml(
        tax_year, language=language, submission_ref=submission_ref, db_path=db_path
    )
    path = render_t4a_xml(return_data, out_path)
    _logger.info("t4a_xml_generated", tax_year=tax_year, slip_count=len(return_data.slips))
    return path


# Re-exported so callers import the payer-identity guard from one place.
__all__ = [
    "MissingT4FilingInfoError",
    "NoEmployerProfileError",
    "NoSlipsError",
    "T4ANoAmountError",
    "assemble_t4a_documents",
    "assemble_t4a_xml",
    "compute_t4a_summary",
    "create_t4a_slip",
    "delete_t4a_slip",
    "generate_t4a_slips_pdf",
    "generate_t4a_summary_pdf",
    "generate_t4a_xml",
    "get_t4a_slip",
    "list_t4a_slips",
    "update_t4a_slip",
]
