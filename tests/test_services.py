"""Persistence tests for the employer, employee, and settings services.

Exercises the CRUD paths against a real migrated SQLite database (the
``initialized_db`` fixture), verifying round-trips, the single-row employer
upsert, employee uniqueness, the not-found path, and settings seeding/saving —
including that money survives as ``Decimal`` and dates as ``date``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, fetch_one
from payette.models import AppSettings, Employee, Employer
from payette.services import (
    DuplicateEmployeeNumberError,
    EmployeeNotFoundError,
    create_employee,
    get_employee,
    get_employer,
    list_employees,
    load_app_settings,
    save_app_settings,
    save_employer,
    seed_default_settings,
    update_employee,
)


def _employee(**overrides: object) -> Employee:
    """Build a valid baseline employee, applying any field overrides."""
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": "046454286",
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


class TestEmployerService:
    """The single-row employer upsert."""

    def test_get_on_fresh_db_returns_none(self, initialized_db: Path) -> None:
        assert get_employer(db_path=initialized_db) is None

    def test_save_then_get_round_trips(self, initialized_db: Path) -> None:
        save_employer(
            Employer(legal_name="Acme Ltd", business_number="123456789RP0001"),
            db_path=initialized_db,
        )
        stored = get_employer(db_path=initialized_db)
        assert stored is not None
        assert stored.legal_name == "Acme Ltd"
        assert stored.business_number == "123456789RP0001"

    def test_save_is_single_row_upsert(self, initialized_db: Path) -> None:
        save_employer(Employer(legal_name="First"), db_path=initialized_db)
        save_employer(
            Employer(legal_name="Second", operating_name="Trade"),
            db_path=initialized_db,
        )
        stored = get_employer(db_path=initialized_db)
        assert stored is not None
        assert stored.legal_name == "Second"
        assert stored.operating_name == "Trade"
        with connect(initialized_db) as conn:
            count = fetch_one(conn, "SELECT COUNT(*) AS n FROM employer")
        assert count is not None and count["n"] == 1


class TestEmployeeService:
    """Employee create/read/list/update paths."""

    def test_create_assigns_id_and_round_trips(self, initialized_db: Path) -> None:
        created = create_employee(_employee(), db_path=initialized_db)
        assert created.id is not None
        fetched = get_employee(created.id, db_path=initialized_db)
        assert fetched is not None
        assert fetched.employee_number == "E001"
        assert fetched.pay_rate == Decimal("2500.00")
        assert isinstance(fetched.pay_rate, Decimal)
        assert fetched.date_of_birth == date(1990, 3, 4)

    def test_department_round_trips(self, initialized_db: Path) -> None:
        # The department/cost-centre column persists and reloads, and is None
        # when unassigned.
        created = create_employee(_employee(department="Engineering"), db_path=initialized_db)
        assert created.id is not None
        fetched = get_employee(created.id, db_path=initialized_db)
        assert fetched is not None
        assert fetched.department == "Engineering"

        plain = create_employee(_employee(employee_number="E002"), db_path=initialized_db)
        assert plain.id is not None
        reloaded = get_employee(plain.id, db_path=initialized_db)
        assert reloaded is not None and reloaded.department is None

    def test_list_is_ordered_by_number(self, initialized_db: Path) -> None:
        create_employee(_employee(employee_number="E002"), db_path=initialized_db)
        create_employee(_employee(employee_number="E001"), db_path=initialized_db)
        numbers = [e.employee_number for e in list_employees(db_path=initialized_db)]
        assert numbers == ["E001", "E002"]

    def test_duplicate_number_rejected(self, initialized_db: Path) -> None:
        create_employee(_employee(), db_path=initialized_db)
        with pytest.raises(DuplicateEmployeeNumberError):
            create_employee(_employee(first_name="Other"), db_path=initialized_db)

    def test_update_persists_changes(self, initialized_db: Path) -> None:
        created = create_employee(_employee(), db_path=initialized_db)
        changed = created.model_copy(
            update={
                "pay_rate": Decimal("2600.00"),
                "status": "terminated",
                "termination_date": date(2026, 6, 30),
            }
        )
        updated = update_employee(changed, db_path=initialized_db)
        assert updated.pay_rate == Decimal("2600.00")
        assert updated.status == "terminated"
        assert updated.termination_date == date(2026, 6, 30)

    def test_update_without_id_raises(self, initialized_db: Path) -> None:
        with pytest.raises(ValueError, match="requires an employee with an id"):
            update_employee(_employee(), db_path=initialized_db)

    def test_update_missing_id_raises_not_found(self, initialized_db: Path) -> None:
        ghost = _employee().model_copy(update={"id": 999})
        with pytest.raises(EmployeeNotFoundError):
            update_employee(ghost, db_path=initialized_db)

    def test_update_to_used_number_rejected(self, initialized_db: Path) -> None:
        create_employee(_employee(employee_number="E001"), db_path=initialized_db)
        second = create_employee(_employee(employee_number="E002"), db_path=initialized_db)
        collide = second.model_copy(update={"employee_number": "E001"})
        with pytest.raises(DuplicateEmployeeNumberError):
            update_employee(collide, db_path=initialized_db)


class TestSettingsService:
    """Settings seeding, saving, and loading."""

    def test_load_on_fresh_db_is_defaults(self, initialized_db: Path) -> None:
        assert load_app_settings(db_path=initialized_db) == AppSettings()

    def test_seed_is_idempotent(self, initialized_db: Path) -> None:
        seed_default_settings(db_path=initialized_db)
        # A user change must survive a second seed (seed only fills gaps).
        save_app_settings(AppSettings(payment_default="eft"), db_path=initialized_db)
        seed_default_settings(db_path=initialized_db)
        assert load_app_settings(db_path=initialized_db).payment_default == "eft"

    def test_save_then_load_round_trips(self, initialized_db: Path) -> None:
        settings = AppSettings(
            payment_default="both",
            next_cheque_number=250,
            default_province="BC",
            paystub_show_ytd=False,
        )
        save_app_settings(settings, db_path=initialized_db)
        assert load_app_settings(db_path=initialized_db) == settings
