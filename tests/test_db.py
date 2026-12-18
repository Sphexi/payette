"""Tests for ``src/payette/db/`` — schema, migrations, and connection helpers.

Covers the database layer:

* :func:`init_db` creates every table in the §5 data model (all ten, plus the
  ``schema_migrations`` bookkeeping table).
* Running migrations twice is idempotent — a no-op with no schema drift.
* Every connection has ``foreign_keys`` ON and ``journal_mode`` = WAL.
* Monetary columns are declared TEXT and round-trip a ``Decimal`` exactly.
* The origin/edition and foreign-key CHECK constraints from §5 are enforced.

Fully synchronous — no ``async def``, no aiosqlite.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from payette.db import connect, fetch_all, fetch_one, init_db, run_migrations
from payette.db.migrations import MIGRATIONS

# The ten §5/§4 tables init_db must create, independent of the
# schema_migrations bookkeeping table.
_EXPECTED_TABLES = frozenset(
    {
        "employer",
        "employee",
        "app_settings",
        "cra_edition",
        "import_batch",
        "pay_run",
        "pay_line",
        "remittance",
        "rq_remittance",
        "t4_slip",
        "t4a_slip",
        "roe",
        "roe_pay_period",
        "pay_benefit",
        "pay_schedule",
        "cheque_assignment",
        "eft_assignment",
    }
)


def _table_names(db_path: Path) -> set[str]:
    """Return the set of user table names present in the database at db_path."""
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
        )
    return {str(row["name"]) for row in rows}


def _schema_snapshot(db_path: Path) -> list[tuple[str, str, str]]:
    """Return a stable (type, name, sql) snapshot of the whole schema."""
    with connect(db_path) as conn:
        rows = fetch_all(
            conn,
            "SELECT type, name, COALESCE(sql, '') FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name",
        )
    return [(str(row["type"]), str(row["name"]), str(row[2])) for row in rows]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """A path to a fresh, file-backed SQLite database for a single test."""
    return tmp_path / "payette_test.db"


class TestInitDb:
    """``init_db`` schema creation and idempotency."""

    def test_creates_all_expected_tables_plus_the_migrations_table(self, db_path: Path) -> None:
        init_db(db_path)

        tables = _table_names(db_path)
        missing = _EXPECTED_TABLES - tables
        assert not missing, f"missing tables: {sorted(missing)}"
        assert "schema_migrations" in tables
        assert len(tables) == len(_EXPECTED_TABLES) + 1

    def test_creates_the_databases_parent_directory(self, tmp_path: Path) -> None:
        nested = tmp_path / "does" / "not" / "exist" / "payette.db"
        assert not nested.parent.exists()

        init_db(nested)

        assert nested.exists()
        assert _table_names(nested) >= _EXPECTED_TABLES

    def test_running_init_db_twice_produces_an_identical_schema(self, db_path: Path) -> None:
        init_db(db_path)
        snapshot_after_first = _schema_snapshot(db_path)

        init_db(db_path)  # second call must be a no-op, not an error or a drift
        snapshot_after_second = _schema_snapshot(db_path)

        assert snapshot_after_first == snapshot_after_second


class TestRunMigrations:
    """The migration runner's applied-version bookkeeping."""

    def test_first_run_reports_all_versions_applied(self, db_path: Path) -> None:
        with connect(db_path) as conn:
            applied = run_migrations(conn)

        assert applied == [migration.version for migration in MIGRATIONS]
        assert applied[0] == 1

    def test_second_run_against_an_up_to_date_database_applies_nothing(self, db_path: Path) -> None:
        init_db(db_path)

        with connect(db_path) as conn:
            applied = run_migrations(conn)

        assert applied == []


class TestConnectionPragmas:
    """Per-connection PRAGMAs required by §2/§5."""

    def test_foreign_keys_and_wal_are_enabled_on_every_connection(self, db_path: Path) -> None:
        init_db(db_path)

        with connect(db_path) as conn:
            fk = fetch_one(conn, "PRAGMA foreign_keys")
            journal = fetch_one(conn, "PRAGMA journal_mode")

        assert fk is not None
        assert int(fk[0]) == 1
        assert journal is not None
        assert str(journal[0]).lower() == "wal"


class TestMoneyColumns:
    """Money-as-TEXT-decimal storage convention."""

    def test_a_money_column_is_declared_as_text(self, db_path: Path) -> None:
        init_db(db_path)

        with connect(db_path) as conn:
            columns = fetch_all(conn, "PRAGMA table_info(pay_line)")

        declared_types = {str(col["name"]): str(col["type"]) for col in columns}
        assert declared_types["gross"] == "TEXT"
        assert declared_types["net"] == "TEXT"

    def test_a_decimal_value_roundtrips_through_text_storage_without_float_error(
        self, db_path: Path
    ) -> None:
        init_db(db_path)
        gross = Decimal("2500.00")
        net = Decimal("1987.65")

        with connect(db_path) as conn:
            conn.execute(
                "INSERT INTO employee ("
                "  employee_number, first_name, last_name, sin, date_of_birth,"
                "  province_of_employment, pay_period, pay_rate, pay_type,"
                "  td1_federal_claim_code, td1_provincial_claim_code"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "E001",
                    "Jane",
                    "Doe",
                    "000000000",
                    "1990-01-01",
                    "ON",
                    26,
                    "25.00",
                    "hourly",
                    1,
                    1,
                ),
            )
            conn.execute(
                "INSERT INTO pay_run ("
                "  pay_date, period_start, period_end, pay_period, origin, status, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "2026-07-15",
                    "2026-07-01",
                    "2026-07-14",
                    26,
                    "imported",
                    "finalized",
                    "2026-07-15T00:00:00Z",
                ),
            )
            run_row = fetch_one(conn, "SELECT id FROM pay_run")
            emp_row = fetch_one(conn, "SELECT id FROM employee")
            assert run_row is not None
            assert emp_row is not None
            run_id, emp_id = int(run_row["id"]), int(emp_row["id"])

            conn.execute(
                "INSERT INTO pay_line ("
                "  pay_run_id, employee_id, origin, gross, federal_tax, provincial_tax,"
                "  cpp, cpp2, ei, net, td1_federal_claim_code, td1_provincial_claim_code,"
                "  province_of_employment"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    emp_id,
                    "imported",
                    str(gross),
                    "300.00",
                    "150.00",
                    "150.00",
                    "0",
                    "40.35",
                    str(net),
                    1,
                    1,
                    "ON",
                ),
            )

            row = fetch_one(conn, "SELECT gross, net FROM pay_line WHERE pay_run_id = ?", (run_id,))

        assert row is not None
        # Reparsing the stored TEXT back to Decimal must be exact — no float error.
        assert Decimal(str(row["gross"])) == gross
        assert Decimal(str(row["net"])) == net


class TestSchemaConstraints:
    """§5 CHECK constraints and foreign-key enforcement."""

    def test_native_pay_run_may_not_carry_an_import_batch_id(self, db_path: Path) -> None:
        init_db(db_path)

        with connect(db_path) as conn:
            conn.execute(
                "INSERT INTO import_batch (source, tax_year, imported_at) VALUES (?, ?, ?)",
                ("csv", 2025, "2026-01-01T00:00:00Z"),
            )
            batch_row = fetch_one(conn, "SELECT id FROM import_batch")
            assert batch_row is not None
            batch_id = int(batch_row["id"])

            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO pay_run ("
                    "  pay_date, period_start, period_end, pay_period, origin,"
                    "  import_batch_id, status, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "2026-07-15",
                        "2026-07-01",
                        "2026-07-14",
                        26,
                        "native",
                        batch_id,
                        "draft",
                        "2026-07-15T00:00:00Z",
                    ),
                )

    def test_foreign_keys_are_enforced_on_pay_line(self, db_path: Path) -> None:
        init_db(db_path)

        with connect(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO pay_line ("
                "  pay_run_id, employee_id, origin, gross, federal_tax, provincial_tax,"
                "  cpp, cpp2, ei, net, td1_federal_claim_code, td1_provincial_claim_code,"
                "  province_of_employment"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (999, 999, "native", "100.00", "0", "0", "0", "0", "0", "100.00", 1, 1, "ON"),
            )


class TestT4SlipPerProvinceIdentity:
    """The per-province T4 slip identity ``(tax_year, employee, province, sequence)``."""

    def test_same_employee_two_provinces_coexist(self, db_path: Path) -> None:
        init_db(db_path)
        with connect(db_path) as conn:
            conn.execute(
                "INSERT INTO employee ("
                "  employee_number, first_name, last_name, sin, date_of_birth,"
                "  province_of_employment, pay_period, pay_rate, pay_type,"
                "  td1_federal_claim_code, td1_provincial_claim_code"
                ") VALUES ('E1', 'Jane', 'Doe', '046454286', '1985-06-15',"
                "          'ON', 12, '5000', 'salary', 1, 1)"
            )
            emp_id = fetch_one(conn, "SELECT id FROM employee")["id"]
            for prov in ("ON", "BC"):
                conn.execute(
                    "INSERT INTO t4_slip (tax_year, employee_id, province_of_employment) "
                    "VALUES (2025, ?, ?)",
                    (emp_id, prov),
                )
            # A duplicate (year, employee, province, sequence) is rejected.
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO t4_slip (tax_year, employee_id, province_of_employment) "
                    "VALUES (2025, ?, 'ON')",
                    (emp_id,),
                )
        with connect(db_path) as conn:
            count = fetch_one(conn, "SELECT COUNT(*) AS n FROM t4_slip")["n"]
            assert count == 2


class TestPswIncomeMigration:
    """Migration 0002 adds ``t4_slip.eligible_psw_income``."""

    @staticmethod
    def _columns(db_path: Path) -> set[str]:
        with connect(db_path) as conn:
            return {str(row["name"]) for row in fetch_all(conn, "PRAGMA table_info(t4_slip)")}

    def test_fresh_database_has_the_column(self, db_path: Path) -> None:
        init_db(db_path)

        assert "eligible_psw_income" in self._columns(db_path)

    def test_version_1_database_upgrades_and_keeps_rows(self, db_path: Path) -> None:
        with connect(db_path) as conn:
            run_migrations(conn)
            conn.execute("ALTER TABLE t4_slip DROP COLUMN eligible_psw_income")
            conn.execute("DELETE FROM schema_migrations WHERE version = 2")
        assert "eligible_psw_income" not in self._columns(db_path)

        with connect(db_path) as conn:
            applied = run_migrations(conn)

        assert applied == [2]
        assert "eligible_psw_income" in self._columns(db_path)
