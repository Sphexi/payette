"""PII-in-logs guardrail tests.

Two layers of assurance that SIN, date of birth, and banking details never reach
the log file:

* the :func:`payette.logging.redact_pii_processor` backstop redacts sensitive
  keys at any nesting depth; and
* the employee service, end-to-end, writes none of an employee's SIN / bank
  account / transit to the actual rotating log file when the employee is created.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payette.logging import configure_logging, redact_pii_processor
from payette.models import Employee
from payette.models.employer import Employer
from payette.services import create_employee, save_employer

_REDACTED = "[REDACTED]"


class TestRedactProcessor:
    """The structlog redaction processor."""

    def test_redacts_top_level_sensitive_keys(self) -> None:
        event = redact_pii_processor(
            None,
            "info",
            {"event": "x", "sin": "046454286", "date_of_birth": "1990-01-01"},
        )
        assert event["sin"] == _REDACTED
        assert event["date_of_birth"] == _REDACTED
        assert event["event"] == "x"

    def test_redacts_nested_banking_details(self) -> None:
        event = redact_pii_processor(
            None,
            "info",
            {"payload": {"bank_account": "999888777", "transit": "12345"}},
        )
        assert event["payload"]["bank_account"] == _REDACTED
        assert event["payload"]["transit"] == _REDACTED

    def test_redacts_master_password_and_key_material(self) -> None:
        # The master password and derived / wrapped key material must never
        # reach the log, at any nesting depth.
        event = redact_pii_processor(
            None,
            "info",
            {
                "password": "correct horse battery staple",
                "master_password": "hunter2hunter2",
                "detail": {"dek": "deadbeef", "wrapped_dek": "cafef00d", "kek": "0011"},
            },
        )
        assert event["password"] == _REDACTED
        assert event["master_password"] == _REDACTED
        assert event["detail"]["dek"] == _REDACTED
        assert event["detail"]["wrapped_dek"] == _REDACTED
        assert event["detail"]["kek"] == _REDACTED

    def test_redacts_prefixed_banking_keys(self) -> None:
        # The employee/employer field names (bank_institution, bank_transit) and
        # the employer settlement account are redacted even though the bare
        # "transit"/"institution_number" keys do not match them.
        event = redact_pii_processor(
            None,
            "info",
            {
                "bank_institution": "003",
                "bank_transit": "12345",
                "eft_settlement_account": "1234567",
            },
        )
        assert event["bank_institution"] == _REDACTED
        assert event["bank_transit"] == _REDACTED
        assert event["eft_settlement_account"] == _REDACTED

    def test_redacts_proprietor_sin_keys(self) -> None:
        # The employer profile's proprietor SIN(s) are PII and must redact even
        # though the bare "sin" key does not match their field names.
        event = redact_pii_processor(
            None,
            "info",
            {"proprietor1_sin": "046454286", "proprietor2_sin": "193456787"},
        )
        assert event["proprietor1_sin"] == _REDACTED
        assert event["proprietor2_sin"] == _REDACTED

    def test_redacts_bare_institution_and_account_keys(self) -> None:
        # EftEntry carries banking under the bare "institution"/"account" field
        # names; both must redact even without a "bank_"/"_number" prefix.
        event = redact_pii_processor(
            None,
            "info",
            {"institution": "004", "transit": "10202", "account": "1234567"},
        )
        assert event["institution"] == _REDACTED
        assert event["transit"] == _REDACTED
        assert event["account"] == _REDACTED

    def test_leaves_non_sensitive_values(self) -> None:
        event = redact_pii_processor(None, "info", {"employee_number": "E001"})
        assert event["employee_number"] == "E001"

    def test_masks_sin_shaped_run_in_free_text(self) -> None:
        # A SIN that slips into an exception/message string (not a sensitive key)
        # is still masked by the free-text backstop.
        event = redact_pii_processor(
            None,
            "error",
            {"event": "worker_task_failed", "error": "bad SIN 046454286 in file"},
        )
        assert "046454286" not in event["error"]
        assert "[REDACTED-SIN]" in event["error"]

    def test_masks_grouped_sin_in_free_text(self) -> None:
        event = redact_pii_processor(None, "error", {"error": "SIN 046 454 286 rejected"})
        assert "046 454 286" not in event["error"]
        assert "[REDACTED-SIN]" in event["error"]

    def test_free_text_backstop_leaves_dates_and_amounts(self) -> None:
        # ISO dates (4-2-2), amounts, and short ids are not SIN-shaped (3-3-3).
        event = redact_pii_processor(
            None, "info", {"event": "run", "pay_date": "2026-01-15", "amount": "1234.56"}
        )
        assert event["pay_date"] == "2026-01-15"
        assert event["amount"] == "1234.56"


@pytest.fixture
def _log_file(tmp_path: Path) -> Iterator[Path]:
    """Configure logging to a temp file, restoring root handlers afterwards."""
    log_file = tmp_path / "payette.log"
    root = logging.getLogger()
    before = list(root.handlers)
    configure_logging(log_file, level="DEBUG")
    try:
        yield log_file
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()


class TestEmployeeCreationLogsNoPii:
    """End-to-end: creating an employee leaks no SIN/DOB/banking to the log."""

    def test_no_sensitive_values_in_log_file(self, initialized_db: Path, _log_file: Path) -> None:
        sin = "046454286"
        bank_account = "999888777"
        bank_transit = "12345"
        create_employee(
            Employee(
                employee_number="E777",
                first_name="Test",
                last_name="Person",
                sin=sin,
                date_of_birth=date(1985, 7, 2),
                province_of_employment="ON",
                pay_period=26,
                pay_rate=Decimal("2000.00"),
                pay_type="salary",
                td1_federal_claim_code=1,
                td1_provincial_claim_code=1,
                bank_institution="001",
                bank_transit=bank_transit,
                bank_account=bank_account,
            ),
            db_path=initialized_db,
        )

        contents = _log_file.read_text(encoding="utf-8")
        # The creation was logged (proves logging is active)...
        assert "employee_created" in contents
        assert "E777" in contents
        # ...but no sensitive value appears anywhere in it.
        assert sin not in contents
        assert bank_account not in contents
        assert "1985-07-02" not in contents

    def test_saving_employer_leaks_no_proprietor_sin(
        self, initialized_db: Path, _log_file: Path
    ) -> None:
        # Saving an unincorporated employer with proprietor SIN(s) writes none
        # of them to the log.
        sin_one = "046454286"
        sin_two = "193456787"
        save_employer(
            Employer(
                legal_name="Jane Doe Plumbing",
                employer_kind="partnership",
                proprietor1_sin=sin_one,
                proprietor2_sin=sin_two,
            ),
            db_path=initialized_db,
        )
        contents = _log_file.read_text(encoding="utf-8")
        assert "employer_saved" in contents  # the save was logged
        assert sin_one not in contents
        assert sin_two not in contents

    def test_sin_in_rendered_traceback_is_redacted(self, _log_file: Path) -> None:
        # Redaction runs after format_exc_info, so a SIN embedded in a raised
        # exception's message is masked even in the rendered traceback string
        # written by exc_info=True.
        sin = "046454286"
        _logger = logging.getLogger("payette.test.traceback")
        try:
            raise ValueError(f"boom for SIN {sin}")
        except ValueError:
            _logger.error("worker_task_failed", exc_info=True)

        contents = _log_file.read_text(encoding="utf-8")
        assert "worker_task_failed" in contents  # the record was written
        assert sin not in contents  # ...but the SIN in the traceback is masked
        assert "[REDACTED-SIN]" in contents
