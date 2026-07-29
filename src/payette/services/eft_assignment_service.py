# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Persisted EFT file-creation-number assignments per pay run.

Every EFT credit file carries a rotating file-creation number (0001-9999) drawn
from ``employer.eft_file_creation_number`` so the bank can tell one submission
from the next. :func:`payette.services.output_service.generate_eft` stamps that
number on the file and advances the employer's counter the first time a run's
file is generated. If the operator regenerates the same run's file (a re-render,
a format change), the number must be **reused** rather than drawn fresh —
otherwise the re-render no longer matches the file already submitted and the
counter races ahead.

This records the ``file_creation_number`` (and the payment-file ``format_key``)
assigned to each run so a regeneration reproduces it exactly. One row per run
(``pay_run_id`` primary key); the row is dropped with its run
(``ON DELETE CASCADE``). No banking value is stored here — only the integer
creation number, the format key, and the assignment timestamp.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from payette.db import connect, execute, fetch_one


@dataclass(frozen=True)
class EftAssignment:
    """The EFT file-creation number assigned to one run's payment file.

    Attributes:
        pay_run_id: The run whose EFT file this number belongs to.
        file_creation_number: The rotating file-creation number (1-9999) stamped
            on the file.
        format_key: The payment-file format the file was written with (e.g.
            ``cpa005``).
    """

    pay_run_id: int
    file_creation_number: int
    format_key: str


def get_eft_assignment(
    pay_run_id: int, *, db_path: Path | str | None = None
) -> EftAssignment | None:
    """Return the recorded EFT assignment for ``pay_run_id``, or ``None``.

    Args:
        pay_run_id: The run to look up.
        db_path: Optional database target. Defaults to the configured database.

    Returns:
        The stored :class:`EftAssignment`, or ``None`` if the run's EFT file has
        not been generated yet.
    """
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            "SELECT pay_run_id, file_creation_number, format_key "
            "FROM eft_assignment WHERE pay_run_id = ?",
            (pay_run_id,),
        )
    if row is None:
        return None
    return EftAssignment(
        pay_run_id=int(row["pay_run_id"]),
        file_creation_number=int(row["file_creation_number"]),
        format_key=str(row["format_key"]),
    )


def record_eft_assignment(
    pay_run_id: int,
    file_creation_number: int,
    format_key: str,
    *,
    db_path: Path | str | None = None,
) -> None:
    """Insert-or-update the EFT assignment for ``pay_run_id``.

    Upserts so a regeneration that changes the payment format keeps the same
    creation number but refreshes the recorded ``format_key``.

    Args:
        pay_run_id: The run whose EFT file was generated.
        file_creation_number: The rotating file-creation number stamped on the file.
        format_key: The payment-file format the file was written with.
        db_path: Optional database target. Defaults to the configured database.
    """
    with connect(db_path) as conn:
        conn.execute("BEGIN")
        try:
            execute(
                conn,
                "INSERT INTO eft_assignment "
                "(pay_run_id, file_creation_number, format_key, assigned_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(pay_run_id) DO UPDATE SET "
                "file_creation_number = excluded.file_creation_number, "
                "format_key = excluded.format_key, "
                "assigned_at = excluded.assigned_at",
                (pay_run_id, file_creation_number, format_key, datetime.now(UTC).isoformat()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
