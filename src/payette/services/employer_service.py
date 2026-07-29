# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Persistence for the single employer profile.

CRUD for the one-and-only ``employer`` row (``id = 1``). The service layer is the
seam between the UI/domain models and the database: it accepts and returns
:class:`~payette.models.employer.Employer` instances and speaks raw parameterized
SQL through the shared :mod:`payette.db` helpers (no ORM). The UI never touches
SQL; it calls :func:`get_employer` / :func:`save_employer`.

Because there is exactly one employer, :func:`save_employer` is an idempotent
*upsert* of row ``1``: the first save inserts it, later saves update it in place.
"""

from __future__ import annotations

from pathlib import Path

from payette.db import connect, execute, fetch_one
from payette.logging import get_logger
from payette.models.employer import EMPLOYER_ID, Employer

_logger = get_logger("payette.services.employer")

# The ``employer`` columns, in a fixed order, excluding the fixed ``id``. Used to
# build the upsert statement and the SELECT projection so they never drift apart.
_EMPLOYER_FIELDS: tuple[str, ...] = (
    "legal_name",
    "operating_name",
    "business_number",
    "rp_account",
    "address_line1",
    "address_line2",
    "city",
    "province",
    "postal_code",
    "country",
    "mailing_address_line1",
    "mailing_address_line2",
    "mailing_city",
    "mailing_province",
    "mailing_postal_code",
    "mailing_country",
    "contact_name",
    "contact_email",
    "contact_phone",
    "remitter_type",
    "rq_remitter_type",
    "rpp_dpsp_registration_number",
    "default_province",
    "eft_originator_id",
    "eft_settlement_institution",
    "eft_settlement_transit",
    "eft_settlement_account",
    "eft_originator_short_name",
    "eft_originator_long_name",
    "eft_file_creation_number",
    # Employer kind + proprietor SIN(s) for the T4 Summary. The
    # SIN columns are sensitive PII; save_employer logs no field values.
    "employer_kind",
    "proprietor1_sin",
    "proprietor2_sin",
)

# Full projection (id first) for reads, matching Employer.from_row's expectations.
EMPLOYER_COLUMNS = "id, " + ", ".join(_EMPLOYER_FIELDS)


def get_employer(*, db_path: Path | str | None = None) -> Employer | None:
    """Return the employer profile, or ``None`` if it has not been saved yet.

    Args:
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The persisted :class:`Employer`, or ``None`` on a fresh database.
    """
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            f"SELECT {EMPLOYER_COLUMNS} FROM employer WHERE id = ?",
            (EMPLOYER_ID,),
        )
    return None if row is None else Employer.from_row(row)


def save_employer(employer: Employer, *, db_path: Path | str | None = None) -> Employer:
    """Insert or update the single employer profile and return the stored row.

    Idempotent upsert of row ``id = 1``: the first call inserts the employer, and
    subsequent calls update it in place. The passed model's ``id`` is ignored in
    favour of the fixed :data:`~payette.models.employer.EMPLOYER_ID` so there is
    never more than one employer row.

    Args:
        employer: The employer profile to persist.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The persisted :class:`Employer`, re-read from the database.
    """
    values = employer.model_dump()
    params: list[object] = [EMPLOYER_ID]
    params.extend(values[field] for field in _EMPLOYER_FIELDS)

    placeholders = ", ".join("?" for _ in range(len(_EMPLOYER_FIELDS) + 1))
    assignments = ", ".join(f"{field} = excluded.{field}" for field in _EMPLOYER_FIELDS)

    with connect(db_path) as conn:
        execute(
            conn,
            f"INSERT INTO employer (id, {', '.join(_EMPLOYER_FIELDS)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT(id) DO UPDATE SET {assignments}",
            params,
        )
        row = fetch_one(
            conn,
            f"SELECT {EMPLOYER_COLUMNS} FROM employer WHERE id = ?",
            (EMPLOYER_ID,),
        )

    if row is None:  # pragma: no cover - internal invariant
        raise RuntimeError("Employer row vanished immediately after upsert")

    # Log only non-sensitive identity fields; the employer row holds no PII.
    _logger.info("employer_saved", legal_name=employer.legal_name)
    return Employer.from_row(row)
