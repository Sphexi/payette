"""Offline tests for the import service (``services/imports``).

Exercise the batch lifecycle against a real migrated SQLite database: creating
finalized and draft batches, per-year splitting, YTD participation (finalized
feeds YTD, draft does not), the QuickBooks draft-completion flow
(replace + finalize), reversal by batch, and the error guards.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.models import Employee
from payette.models.imports import ImportedLineInput
from payette.services import (
    EmptyBatchError,
    MixedTaxYearError,
    UnknownEmployeeError,
    batch_status,
    create_employee,
    create_import_batch,
    create_import_batches,
    finalize_batch,
    get_batch_lines,
    get_lines,
    list_import_batches,
    list_runs,
    replace_draft_batch_lines,
    reverse_batch,
    ytd_totals,
)


def _employee(**overrides: object) -> Employee:
    base: dict[str, object] = {
        "employee_number": "E001",
        "first_name": "Jane",
        "last_name": "Doe",
        "sin": "046454286",
        "date_of_birth": date(1990, 3, 4),
        "province_of_employment": "ON",
        "pay_period": 12,
        "pay_rate": Decimal("2000.00"),
        "pay_type": "salary",
        "td1_federal_claim_code": 1,
        "td1_provincial_claim_code": 1,
    }
    base.update(overrides)
    return Employee(**base)  # type: ignore[arg-type]


def _line(employee_id: int, pay_date: date, **overrides: object) -> ImportedLineInput:
    base: dict[str, object] = {
        "employee_id": employee_id,
        "pay_date": pay_date,
        "gross": Decimal("2000.00"),
        "federal_tax": Decimal("300.00"),
        "provincial_tax": Decimal("100.00"),
        "cpp": Decimal("110.00"),
        "ei": Decimal("30.00"),
        "net": Decimal("1460.00"),
    }
    base.update(overrides)
    return ImportedLineInput(**base)  # type: ignore[arg-type]


@pytest.fixture
def employee_id(initialized_db: Path) -> int:
    emp = create_employee(_employee(), db_path=initialized_db)
    assert emp.id is not None
    return emp.id


class TestCreateBatch:
    def test_finalized_batch_creates_imported_run_and_lines(
        self, initialized_db: Path, employee_id: int
    ) -> None:
        batch = create_import_batch(
            source="csv",
            tax_year=2026,
            lines=[_line(employee_id, date(2026, 1, 31))],
            db_path=initialized_db,
        )
        assert batch.id is not None
        assert batch.row_count == 1
        runs = list_runs(db_path=initialized_db)
        assert len(runs) == 1
        assert runs[0].origin == "imported"
        assert runs[0].status == "finalized"
        assert runs[0].edition_id is None
        assert runs[0].import_batch_id == batch.id
        lines = get_lines(runs[0].id, db_path=initialized_db)  # type: ignore[arg-type]
        assert lines[0].origin == "imported"
        assert lines[0].employer_cpp == 0  # employer-side stays zero for imports

    def test_empty_batch_is_rejected(self, initialized_db: Path) -> None:
        with pytest.raises(EmptyBatchError):
            create_import_batch(source="csv", tax_year=2026, lines=[], db_path=initialized_db)

    def test_off_year_line_is_rejected(self, initialized_db: Path, employee_id: int) -> None:
        with pytest.raises(MixedTaxYearError):
            create_import_batch(
                source="csv",
                tax_year=2026,
                lines=[_line(employee_id, date(2025, 12, 31))],
                db_path=initialized_db,
            )

    def test_unknown_employee_is_rejected(self, initialized_db: Path) -> None:
        with pytest.raises(UnknownEmployeeError):
            create_import_batch(
                source="csv",
                tax_year=2026,
                lines=[_line(9999, date(2026, 1, 31))],
                db_path=initialized_db,
            )

    def test_multi_year_lines_split_into_one_batch_per_year(
        self, initialized_db: Path, employee_id: int
    ) -> None:
        batches = create_import_batches(
            source="quickbooks",
            lines=[
                _line(employee_id, date(2024, 3, 1)),
                _line(employee_id, date(2025, 3, 1)),
                _line(employee_id, date(2025, 4, 1)),
            ],
            finalize=False,
            db_path=initialized_db,
        )
        assert [b.tax_year for b in batches] == [2024, 2025]
        assert [b.row_count for b in batches] == [1, 2]


class TestYtdParticipation:
    def test_finalized_imported_feeds_ytd(self, initialized_db: Path, employee_id: int) -> None:
        create_import_batch(
            source="csv",
            tax_year=2026,
            lines=[_line(employee_id, date(2026, 1, 31))],
            finalize=True,
            db_path=initialized_db,
        )
        totals = ytd_totals(employee_id, 2026, date(2026, 6, 1), db_path=initialized_db)
        assert totals.cpp == Decimal("110.00")
        assert totals.ei == Decimal("30.00")
        assert totals.pensionable == Decimal("2000.00")

    def test_draft_imported_does_not_feed_ytd(self, initialized_db: Path, employee_id: int) -> None:
        create_import_batch(
            source="quickbooks",
            tax_year=2026,
            lines=[_line(employee_id, date(2026, 1, 31))],
            finalize=False,
            db_path=initialized_db,
        )
        totals = ytd_totals(employee_id, 2026, date(2026, 6, 1), db_path=initialized_db)
        assert totals.cpp == Decimal("0")
        assert totals.pensionable == Decimal("0")


class TestDraftCompletion:
    def test_replace_then_finalize_updates_and_feeds_ytd(
        self, initialized_db: Path, employee_id: int
    ) -> None:
        # A QuickBooks-style draft: whole withholding lumped in federal_tax.
        batch = create_import_batch(
            source="quickbooks",
            tax_year=2026,
            lines=[
                _line(
                    employee_id,
                    date(2026, 1, 31),
                    federal_tax=Decimal("540.00"),
                    provincial_tax=Decimal("0"),
                    cpp=Decimal("0"),
                    ei=Decimal("0"),
                    net=Decimal("1460.00"),
                )
            ],
            finalize=False,
            db_path=initialized_db,
        )
        assert batch.id is not None
        assert batch_status(batch.id, db_path=initialized_db) == "draft"

        # Operator re-splits the lump; net stays fixed at 1460.
        stored = get_batch_lines(batch.id, db_path=initialized_db)
        assert stored[0].pay_period == 12  # employee frequency preserved
        replace_draft_batch_lines(
            batch.id,
            [_line(employee_id, date(2026, 1, 31))],  # 300/100/110/30 split, net 1460
            db_path=initialized_db,
        )
        # Still draft, so YTD is untouched.
        assert ytd_totals(employee_id, 2026, date(2026, 6, 1), db_path=initialized_db).cpp == 0

        finalize_batch(batch.id, db_path=initialized_db)
        assert batch_status(batch.id, db_path=initialized_db) == "finalized"
        totals = ytd_totals(employee_id, 2026, date(2026, 6, 1), db_path=initialized_db)
        assert totals.cpp == Decimal("110.00")


class TestReversal:
    def test_reverse_deletes_runs_lines_and_batch(
        self, initialized_db: Path, employee_id: int
    ) -> None:
        batch = create_import_batch(
            source="csv",
            tax_year=2026,
            lines=[_line(employee_id, date(2026, 1, 31))],
            db_path=initialized_db,
        )
        assert batch.id is not None
        assert len(list_runs(db_path=initialized_db)) == 1

        reverse_batch(batch.id, db_path=initialized_db)
        assert list_import_batches(db_path=initialized_db) == []
        assert list_runs(db_path=initialized_db) == []
        # YTD is back to zero once the batch is reversed.
        assert ytd_totals(employee_id, 2026, date(2026, 6, 1), db_path=initialized_db).cpp == 0
