# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Persistence for employee profiles.

CRUD for the ``employee`` table, mediating between
:class:`~payette.models.employee.Employee` domain models and the database via the
shared :mod:`payette.db` helpers (raw parameterized SQL, no ORM). Monetary fields
are written as canonical decimal TEXT and dates as ISO strings; reads reconstruct
typed models through :meth:`Employee.from_row`.

Sensitive-PII discipline
------------------------
SIN, date of birth, and banking details pass through this layer but are **never**
included in a log call — the log lines here carry only the employee id, employee
number, and (non-sensitive) name. A ``sin`` value is never logged even on error.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal
from pathlib import Path

from payette.db import connect, execute, fetch_all, fetch_one
from payette.logging import get_logger
from payette.models.employee import Employee

_logger = get_logger("payette.services.employee")


class EmployeeServiceError(Exception):
    """Base class for employee-persistence errors."""


class DuplicateEmployeeNumberError(EmployeeServiceError):
    """Raised when creating/updating an employee with an in-use employee number.

    The ``employee_number`` column is UNIQUE; this surfaces the conflict as a
    domain error instead of a raw :class:`sqlite3.IntegrityError`.
    """


class EmployeeNotFoundError(EmployeeServiceError):
    """Raised when updating an employee id that is not present."""


# The ``employee`` columns in a fixed order, excluding the autoincrement ``id``.
_EMPLOYEE_FIELDS: tuple[str, ...] = (
    "employee_number",
    "first_name",
    "middle_name",
    "last_name",
    "sin",
    "date_of_birth",
    "address_line1",
    "address_line2",
    "city",
    "province",
    "postal_code",
    "country",
    "email",
    "phone",
    "department",
    "province_of_employment",
    "pay_period",
    "pay_rate",
    "pay_type",
    "td1_federal_claim_code",
    "td1_provincial_claim_code",
    "additional_tax",
    "rpp_default",
    "group_rrsp_default",
    "charitable_donations_default",
    "union_dues_default",
    "cpp_exempt_reason",
    "ei_exempt_reason",
    "cpt30_effective_date",
    "prescribed_zone_deduction",
    "authorized_annual_deductions",
    "on_dependants_count",
    "on_disabled_dependants_count",
    "no_income_tax",
    "multiple_employers",
    "hire_date",
    "termination_date",
    "status",
    "payment_method",
    "bank_institution",
    "bank_transit",
    "bank_account",
    "dental_benefit_code",
    "employment_code",
)

# Full projection (id first) for reads, matching Employee.from_row's expectations.
EMPLOYEE_COLUMNS = "id, " + ", ".join(_EMPLOYEE_FIELDS)

# Fields persisted as canonical decimal TEXT (money) and as ISO date TEXT.
_MONEY_FIELDS: frozenset[str] = frozenset(
    {
        "pay_rate",
        "additional_tax",
        "rpp_default",
        "group_rrsp_default",
        "charitable_donations_default",
        "union_dues_default",
        "prescribed_zone_deduction",
        "authorized_annual_deductions",
    }
)
_DATE_FIELDS: frozenset[str] = frozenset(
    {"date_of_birth", "hire_date", "termination_date", "cpt30_effective_date"}
)


def _storage_value(field: str, value: object) -> object:
    """Convert a model field value to its stored representation.

    Money fields serialise to a canonical ``Decimal`` string (never float, Rule
    1) and date fields to ISO-8601 TEXT; everything else passes through
    unchanged. ``None`` is preserved for nullable columns.

    Args:
        field: The column/field name.
        value: The model's value for that field.

    Returns:
        The value to bind into the SQL statement.
    """
    if value is None:
        return None
    if field in _MONEY_FIELDS and isinstance(value, Decimal):
        return str(value)
    if field in _DATE_FIELDS and isinstance(value, date):
        return value.isoformat()
    return value


def _params_for(employee: Employee) -> list[object]:
    """Build the ordered bind parameters for ``_EMPLOYEE_FIELDS``."""
    values = employee.model_dump()
    return [_storage_value(field, values[field]) for field in _EMPLOYEE_FIELDS]


def list_employees(*, db_path: Path | str | None = None) -> list[Employee]:
    """Return all employees, ordered by employee number.

    Args:
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        Every :class:`Employee`, ordered by ``employee_number`` (empty if none).
    """
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            f"SELECT {EMPLOYEE_COLUMNS} FROM employee ORDER BY employee_number ASC",
        )
    return [Employee.from_row(row) for row in rows]


def get_employee(employee_id: int, *, db_path: Path | str | None = None) -> Employee | None:
    """Return the employee with ``employee_id``, or ``None`` if not present.

    Args:
        employee_id: The primary key to look up.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The matching :class:`Employee`, or ``None``.
    """
    with connect(db_path) as conn:
        row = fetch_one(
            conn,
            f"SELECT {EMPLOYEE_COLUMNS} FROM employee WHERE id = ?",
            (employee_id,),
        )
    return None if row is None else Employee.from_row(row)


def create_employee(employee: Employee, *, db_path: Path | str | None = None) -> Employee:
    """Insert a new employee and return it with its assigned id.

    Args:
        employee: The employee to insert. Its ``id`` is ignored (assigned by the
            database).
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The persisted :class:`Employee`, re-read with its new ``id``.

    Raises:
        DuplicateEmployeeNumberError: If ``employee_number`` is already in use.
    """
    placeholders = ", ".join("?" for _ in _EMPLOYEE_FIELDS)
    with connect(db_path) as conn:
        try:
            cursor = execute(
                conn,
                f"INSERT INTO employee ({', '.join(_EMPLOYEE_FIELDS)}) VALUES ({placeholders})",
                _params_for(employee),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateEmployeeNumberError(
                f"Employee number {employee.employee_number!r} is already in use"
            ) from exc
        new_id = cursor.lastrowid
        row = fetch_one(
            conn,
            f"SELECT {EMPLOYEE_COLUMNS} FROM employee WHERE id = ?",
            (new_id,),
        )

    if row is None:  # pragma: no cover - internal invariant
        raise EmployeeServiceError("Employee row vanished immediately after insert")

    # PII-safe log: id, number, and name only — never SIN/DOB/banking.
    _logger.info(
        "employee_created",
        employee_id=new_id,
        employee_number=employee.employee_number,
        name=employee.full_name,
    )
    return Employee.from_row(row)


def update_employee(employee: Employee, *, db_path: Path | str | None = None) -> Employee:
    """Update an existing employee and return the stored row.

    Args:
        employee: The employee to update; its ``id`` must be set and present.
        db_path: Optional database target, forwarded to
            :func:`payette.db.connect`. Defaults to the configured database.

    Returns:
        The persisted :class:`Employee`, re-read from the database.

    Raises:
        ValueError: If ``employee.id`` is ``None`` (nothing to update).
        EmployeeNotFoundError: If no employee has that id.
        DuplicateEmployeeNumberError: If the new ``employee_number`` collides
            with another employee.
    """
    if employee.id is None:
        raise ValueError("update_employee requires an employee with an id")

    assignments = ", ".join(f"{field} = ?" for field in _EMPLOYEE_FIELDS)
    params = _params_for(employee)
    params.append(employee.id)

    with connect(db_path) as conn:
        try:
            cursor = execute(
                conn,
                f"UPDATE employee SET {assignments} WHERE id = ?",
                params,
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateEmployeeNumberError(
                f"Employee number {employee.employee_number!r} is already in use"
            ) from exc
        if cursor.rowcount == 0:
            raise EmployeeNotFoundError(f"No employee with id {employee.id}")
        row = fetch_one(
            conn,
            f"SELECT {EMPLOYEE_COLUMNS} FROM employee WHERE id = ?",
            (employee.id,),
        )

    if row is None:  # pragma: no cover - internal invariant
        raise EmployeeServiceError("Employee row vanished immediately after update")

    _logger.info(
        "employee_updated",
        employee_id=employee.id,
        employee_number=employee.employee_number,
        name=employee.full_name,
    )
    return Employee.from_row(row)
